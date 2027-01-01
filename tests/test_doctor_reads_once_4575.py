# SPDX-License-Identifier: Apache-2.0
"""``doctor`` reads each contact record and each page once, and the break-glass grants are
read again only when they changed (athenaeum#4575). Counts, never times. Everything here is
invented.
"""

from __future__ import annotations

import copy
import os
from collections import Counter
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from athenaeum import doctor, pii
from athenaeum.access import admin
from athenaeum.access.vocab import Reason
from athenaeum.cli import main
from athenaeum.contact_record_check import check_contact_record_owners, check_marks
from athenaeum.models import render_frontmatter
from athenaeum.pass_memo import looked, only_looking
from athenaeum.raw_screening import screen_raw_intake
from athenaeum.storage import dir_view, facade, load_config, local, place
from athenaeum.storage.backends import git as git_backend
from athenaeum.storage.facade import StorageFacade
from athenaeum.storage.wiki_dir import DirView
from tests import test_access_break_glass as glass
from tests.privacy_support import MAPPED, opened, page, seed
from tests.test_large_store_reads_4574 import _put as put
from tests.test_page_rules import git

_fresh_locations, clock = glass._fresh_locations, glass.clock

MANY = 300
HISTORY = {"storage": {**MAPPED["storage"], "history": "git"}}


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    pages = {f"p{n:03}.md": page(f"p{n:03}", "person", f"Person {n}") for n in range(MANY)}
    made = seed(tmp_path / "k", HISTORY, pages=pages)
    for path in (made / "wiki").glob("*.md"):
        put(path, path.read_text(encoding="utf-8"))
    (made / "vault").mkdir()
    for n in range(MANY):
        said = {"pii": True, "uid": f"p{n:03}", "contact_of": f"Person {n}"}
        mail = {"emails": [f"p{n}@example.com"]}
        _record(made, f"r{n:03}.md", **said, **mail)
    # A second record of the same person, and a marked one behind a first that is not.
    _record(made, "s001.md", pii=True, uid="p001", do_not_email={"value": True, "reason": "asked"})
    git(made, "init", "-q")
    git(made, "add", "-A")
    git(made, "commit", "-qm", "start")
    return made


def _record(root: Path, name: str, **meta: Any) -> None:
    (root / "vault" / name).write_text(render_frontmatter(meta) + "\n", encoding="utf-8")


@pytest.fixture()
def reads(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """How often each ``<folder>/<file>`` was read."""
    found: Counter[str] = Counter()
    gate = DirView._access

    def counted(self: Any, op: str, name: str = "", **more: Any) -> Any:
        if op == "read":
            found[f"{Path(self._root).name}/{name}"] += 1
        return gate(self, op, name, **more)

    monkeypatch.setattr(DirView, "_access", counted)
    bytes_of = StorageFacade.read  # what an index reads its pages through

    def read(self: Any, ref: Any, *args: Any, **more: Any) -> Any:
        found[f"wiki/{ref.name}"] += 1
        return bytes_of(self, ref, *args, **more)

    monkeypatch.setattr(StorageFacade, "read", read)
    return found


def _doctor(root: Path, tmp_path: Path) -> int:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return main(["doctor", "--path", str(root), "--home", str(home)])


def _of(reads: Counter[str], folder: str, start: str) -> dict[str, int]:
    return {n: c for n, c in reads.items() if n.startswith(f"{folder}/{start}")}


def test_doctor_reads_each_contact_record_once(
    root: Path, tmp_path: Path, reads: Counter[str], capsys: Any
) -> None:
    _doctor(root, tmp_path)
    report = capsys.readouterr().out
    assert "do_not_email_marks" in report
    records = _of(reads, "vault", "r") | _of(reads, "vault", "s")
    assert len(records) == MANY + 1
    assert set(records.values()) == {1}


def test_doctor_reads_each_page_once_after_a_run_looked_at_them(
    root: Path, tmp_path: Path, reads: Counter[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(place, "_SETTLED_NS", -(10**18))
    with opened(root) as store:
        screen_raw_intake(store, load_config(root))
    reads.clear()
    _doctor(root, tmp_path)
    pages = _of(reads, "wiki", "p")
    assert len(pages) == MANY
    assert set(pages.values()) == {1}


def test_the_checks_say_the_same_with_and_without_the_memory(root: Path) -> None:
    _record(root, "t002.md", pii=True, uid="p002", contact_of="Person 9", emails=["x@example.com"])
    (root / "vault" / "u.md").write_text("---\nuid: p003\nname: [x\n---\n", encoding="utf-8")
    cfg = load_config(root)
    with opened(root) as store:
        apart = check_marks(store, cfg), check_contact_record_owners(store, cfg)
        with only_looking():
            together = check_marks(store, cfg), check_contact_record_owners(store, cfg)
    assert together == apart
    assert apart[0].not_seen == ["Person 1 (p001)", "Person 3 (p003)"]
    assert apart[1].taken_over == (("Person 9 (p009)", "Person 2 (p002)"),)
    assert apart[1].unread == 1


def test_a_mark_on_the_page_counts_as_before(root: Path) -> None:
    path = root / "wiki" / "p001.md"
    text = path.read_text("utf-8")
    path.write_text(text.replace("name:", "do_not_email: true\nname:", 1), encoding="utf-8")
    with opened(root) as store:
        assert check_marks(store, load_config(root)).not_seen == []


def test_nothing_is_kept_outside_a_command_that_only_looks(root: Path) -> None:
    path = root / "vault" / "r001.md"
    with opened(root):
        assert pii.read_bounce_record(path)["uid"] == "p001"
        _record(root, "r001.md", pii=True, uid="p007")
        assert pii.read_bounce_record(path)["uid"] == "p007"


def test_what_one_check_changes_no_other_sees(root: Path) -> None:
    path = root / "vault" / "r001.md"
    with opened(root), only_looking():
        first = pii.read_bounce_record(path)
        whole = copy.deepcopy(first)
        first["emails"].append("more@example.com")
        assert pii.read_bounce_record(path) == whole


def test_an_error_is_not_kept() -> None:
    answers: list[Any] = [OSError("busy"), 7]

    def read() -> int:
        found = answers.pop(0)
        if isinstance(found, Exception):
            raise found
        return int(found)

    with only_looking():
        with pytest.raises(OSError, match="busy"):
            looked("k", read)
        assert looked("k", read) == 7
        assert looked("k", read) == 7


def test_the_history_is_walked_once_for_the_attribution_files(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    walks = []
    ask = git_backend._git_z

    def counted(where: Any, *args: str, **more: Any) -> Any:
        if args[0] == "log":
            walks.append(args)
        return ask(where, *args, **more)

    monkeypatch.setattr(git_backend, "_git_z", counted)
    for folder in ("wiki/_attribution", "Wiki/_Attribution", "excluded/_attribution"):
        (root / folder).mkdir(parents=True, exist_ok=True)
        (root / folder / "one.jsonl").write_text("{}\n", encoding="utf-8")
    git(root, "add", "-Af")
    git(root, "commit", "-qm", "from before")
    # Both spellings are one folder on a disk that ignores case, and two on one that does not.
    spelled = {name.name for name in root.iterdir() if name.name.casefold() == "wiki"}
    with opened(root) as store:
        found = doctor.check_attribution_files(load_config(root), store)
    assert len(walks) == 1
    assert found.status == "warn"
    held = f"earlier commits hold {len(spelled)} private attribution file(s) under wiki/"
    assert held in found.detail


# -- a line before a check that takes long ---------------------------------------------------


def test_a_large_store_is_told_before_each_long_check(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setattr(doctor, "_MANY_PAGES", MANY)
    seen: list[str] = []
    marks = doctor.check_do_not_email_marks

    def check(*args: Any) -> Any:
        seen.append(capsys.readouterr().err)
        return marks(*args)

    monkeypatch.setattr(doctor, "check_do_not_email_marks", check)
    _doctor(root, tmp_path)
    assert "do_not_email_marks: looking for do-not-email marks" in seen[0]
    assert "attribution_files: " not in seen[0]
    after = capsys.readouterr()
    assert "attribution_files: " in after.err
    assert "this can take a while" not in after.out


def test_a_small_store_is_told_nothing(root: Path, tmp_path: Path, capsys: Any) -> None:
    _doctor(root, tmp_path)
    assert "this can take a while" not in capsys.readouterr().err


# -- the grants ------------------------------------------------------------------------------


@pytest.fixture()
def opens(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Every time the file of the grants is opened."""
    found: list[Path] = []
    get = local.State.get

    def counted(self: Any) -> Any:
        if self.path.name == "access-break-glass.json":
            found.append(self.path)
        return get(self)

    monkeypatch.setattr(local.State, "get", counted)
    return found


@pytest.fixture()
def settled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin, "_SETTLED_NS", -(10**18))


@pytest.mark.usefixtures("settled")
def test_every_read_under_a_grant_is_a_row_though_the_grants_are_read_once(
    tmp_path: Path, clock: glass.Clock, opens: list[Path]
) -> None:
    authz = glass._authz(tmp_path, clock)
    record = glass._grant(authz, tmp_path, clock)
    # On Linux one tick of the clock can cover the write and the rename. Equal times prove
    # nothing, and the file would be read each time, as is right.
    file = tmp_path / "cache" / "access-break-glass.json"
    was = file.stat()
    os.utime(file, ns=(was.st_atime_ns, was.st_mtime_ns - 10**9))
    before = len(glass._rows(tmp_path))
    opens.clear()
    for _ in range(25):
        assert authz.check(glass._reader("bob"), "read", "team").allowed
    assert len(opens) == 1
    rows = glass._rows(tmp_path)[before:]
    assert len(rows) == 25
    assert {row["reason"] for row in rows} == {Reason.GRANTED_BREAK_GLASS.value}
    assert {row["reason_ref"] for row in rows} == {record.reason_ref}


@pytest.mark.usefixtures("settled")
def test_no_file_of_grants_is_looked_for_and_not_opened(
    tmp_path: Path, clock: glass.Clock, opens: list[Path]
) -> None:
    authz = glass._authz(tmp_path, clock)
    for _ in range(25):
        assert not authz.check(glass._reader("bob"), "read", "team").allowed
    assert len(opens) <= 1
    glass._grant(authz, tmp_path, clock)
    assert authz.check(glass._reader("bob"), "read", "team").allowed


@pytest.mark.usefixtures("settled")
def test_a_grant_ends_at_the_next_read(tmp_path: Path, clock: glass.Clock) -> None:
    authz = glass._authz(tmp_path, clock)
    bob = glass._reader("bob")
    first = glass._grant(authz, tmp_path, clock)
    assert authz.check(bob, "read", "team").allowed
    admin.revoke(
        authz, glass.access.context.cli(), first.id, cache_dir=tmp_path / "cache", clock=clock
    )
    assert not authz.check(bob, "read", "team").allowed
    glass._grant(authz, tmp_path, clock, expires="1h")
    assert authz.check(bob, "read", "team").allowed
    clock.now += timedelta(hours=1)  # no file changes: the clock alone ends it
    assert not authz.check(bob, "read", "team").allowed


def test_grants_changed_a_moment_ago_are_read_each_time(
    tmp_path: Path, clock: glass.Clock, opens: list[Path]
) -> None:
    authz = glass._authz(tmp_path, clock)
    glass._grant(authz, tmp_path, clock)
    opens.clear()
    for _ in range(3):
        assert authz.check(glass._reader("bob"), "read", "team").allowed
    assert len(opens) >= 3


@pytest.mark.usefixtures("settled")
def test_grants_on_a_disk_without_a_change_time_are_read_each_time(
    tmp_path: Path, clock: glass.Clock, opens: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    authz = glass._authz(tmp_path, clock)
    glass._grant(authz, tmp_path, clock)
    monkeypatch.setattr(local.State, "stamp", lambda self: (1, 1, 2, 3))
    opens.clear()
    for _ in range(3):
        assert authz.check(glass._reader("bob"), "read", "team").allowed
    assert len(opens) >= 3


@pytest.mark.usefixtures("settled")
def test_grants_in_a_folder_that_became_part_of_a_store_count_no_more(
    tmp_path: Path, clock: glass.Clock
) -> None:
    """As before: the machine's files are never read from inside a store."""
    authz = glass._authz(tmp_path, clock)
    glass._grant(authz, tmp_path, clock)
    who = {"cache_dir": tmp_path / "cache", "now": clock.now}
    assert len(admin.active_for("person:bob", **who)) == 1
    local.register_store_location(tmp_path / "cache")
    assert admin.active_for("person:bob", **who) == ()


@pytest.mark.usefixtures("settled")
def test_grants_that_cannot_be_read_are_none(
    tmp_path: Path, clock: glass.Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    authz = glass._authz(tmp_path, clock)
    glass._grant(authz, tmp_path, clock)
    who = {"cache_dir": tmp_path / "cache", "now": clock.now}
    assert len(admin.active_for("person:bob", **who)) == 1

    def shut(self: Any) -> Any:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(local.State, "stamp", shut)
    assert admin.active_for("person:bob", **who) == ()


# -- a listing -------------------------------------------------------------------------------


def test_a_listing_looks_up_the_audit_ledgers_once(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = []
    find = facade._audit_ledgers

    def counted() -> Any:
        asked.append(1)
        return find()

    monkeypatch.setattr(facade, "_audit_ledgers", counted)
    with opened(root) as store:
        asked.clear()
        listed = dir_view(store.directory("wiki")).files.list(recursive=False, pattern="*.md")
    assert len(listed) == MANY
    assert len(asked) <= 2


@pytest.mark.parametrize("how", ["itself", "hard link", "link", "other case"])
def test_a_listing_never_shows_an_audit_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    ledger = (folder if how in ("itself", "other case") else tmp_path) / "audit.jsonl"
    ledger.write_text("{}\n", encoding="utf-8")
    (folder / "plain.jsonl").write_text("{}\n", encoding="utf-8")
    if how == "hard link":
        (folder / "x.jsonl").hardlink_to(ledger)
    elif how == "link":
        (folder / "x.jsonl").symlink_to(ledger)
    said = ledger.with_name("AUDIT.jsonl") if how == "other case" else ledger
    monkeypatch.setattr(facade, "_audit_ledgers", lambda: [said])
    assert [m.key.name for m in dir_view(folder).files.list()] == ["plain.jsonl"]
