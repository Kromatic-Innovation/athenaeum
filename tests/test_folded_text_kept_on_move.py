# SPDX-License-Identifier: Apache-2.0
"""A folded page that a privacy rule moves keeps its text from before the fold.

Every person here is invented."""

from __future__ import annotations

import json
import re
import subprocess
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import storage_move
from athenaeum.cli import main
from athenaeum.fold_bodies import stash_page
from athenaeum.models import parse_frontmatter
from athenaeum.pii import iter_contact_records
from athenaeum.recall_service import entity_read
from athenaeum.storage import UndoError, load_config, private_page_with
from tests.privacy_support import (
    MAPPED,
    PERSON_UID,
    VAULT_ADAPTER,
    Model,
    compile_store,
    opened,
    page,
    seed,
)
from tests.test_fold_keeps_all_4556 import GONE, OTHER, STAYS, approve_merge
from tests.test_page_rules import MOVED, holding, move

WORDS = "zzbefore the fold.\n"
KEPT = f"{MOVED}/_folded-{GONE}"
RULE = {"name": "people", "select": {"page_type": "person"}, "to": {"store": "vault"}}


@pytest.fixture(params=["git", "none"])
def root(request: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two pages were folded into one, and then a rule keeps both private."""
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    config = yaml.safe_load(yaml.safe_dump(MAPPED))
    config["storage"] = {"history": request.param, "adapters": VAULT_ADAPTER}
    pages = {
        STAYS: page(PERSON_UID, "person", "Ada Quill"),
        GONE: page(OTHER, "person", "Ada Q", WORDS),
    }
    path = seed(tmp_path / "k", config, pages=pages)
    if request.param == "git":
        (path / ".gitignore").write_text("vault/\n", encoding="utf-8")
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "start"]):
            subprocess.run(["git", "-C", str(path), *args], check=True)
    approve_merge(path)
    assert "zzbefore" not in (path / "wiki" / GONE).read_text(encoding="utf-8")
    config["privacy"] = {"rules": [RULE]}
    (path / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    return path


def _whole(root: Path) -> None:
    assert not (root / "wiki" / GONE).exists()
    meta, body = parse_frontmatter((root / KEPT).read_text(encoding="utf-8"))
    assert meta["uid"] == OTHER and "status" not in meta and body.strip().endswith(WORDS.strip())


@pytest.mark.parametrize("how", ["live", "batch", "command"])
def test_the_text_is_kept_beside_the_stub(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, how: str
) -> None:
    if how == "command":
        assert main(["storage", "move-private", "--apply", "--path", str(root)]) == 0
        assert f"whole-pages/_folded-{GONE}" in capsys.readouterr().out
    else:
        assert compile_store(root, Model({}), monkeypatch, batch=how == "batch") == 0
    _whole(root)
    # Nowhere else: not in the wiki, an index or an undo copy.
    assert {name for name in holding(root, "zzbefore") if not name.startswith("vault/")} == set()
    reports = {name for name in holding(tmp_path / "cache", "zzbefore")}
    assert reports == set()


def test_unfold_says_where_the_text_is_and_changes_nothing(root: Path, capsys: Any) -> None:
    move(root)
    capsys.readouterr()
    for wanted in (GONE, GONE.removesuffix(".md"), OTHER):
        assert main(["decisions", "unfold", wanted, "--apply", "--json", "--path", str(root)]) == 1
        said = json.loads(capsys.readouterr().out)
        assert (said["store"], said["texts"]) == ("vault", [f"whole-pages/_folded-{GONE}"])
    _whole(root)
    (root / MOVED / GONE).write_bytes((root / KEPT).read_bytes())  # what it says to do
    assert main(["decisions", "unfold", GONE, "--path", str(root)]) == 2
    assert main(["decisions", "unfold", "nobody", "--path", str(root)]) == 2


def test_the_page_with_the_uid_is_still_the_stub(root: Path) -> None:
    move(root)
    with opened(root) as store:
        found = private_page_with(store, load_config(root), OTHER)
    assert found == root / MOVED / GONE


def _reads(root: Path, capsys: Any) -> dict[str, Any]:
    """What everything that reads the private folder says."""
    with opened(root) as store:
        config = load_config(root)
        asked = partial(entity_read, store, OTHER, page_class="person", config=config)
        answer: dict[str, Any] = {
            "entity": asked(include_excluded=True),
            "withheld": asked(include_excluded=False),
            "plan": storage_move.plan_ruled_pages(config, store),
            "records": [path.name for path in iter_contact_records(root / MOVED)],
        }
    capsys.readouterr()
    for command in (["doctor"], ["repair", "--all"], ["reindex"], ["recall", "zzbefore"]):
        where = "--knowledge-root" if command[0] == "repair" else "--path"
        code = main([*command, where, str(root)])
        said = re.sub(
            r"duration_ms\W+\d+|T[\d:.]+\+00:00|\d+(\.\d+)? ?m?s\b", "", capsys.readouterr().out
        )
        answer[command[0]] = (code, said.splitlines())
    return answer


def test_nothing_reads_the_kept_text_as_a_page(root: Path, tmp_path: Path, capsys: Any) -> None:
    move(root)
    _reads(root, capsys)  # builds what is built once
    with_text = _reads(root, capsys)
    (root / KEPT).rename(tmp_path / "away.md")
    without = _reads(root, capsys)
    assert without == with_text
    assert "zzbefore" not in str(with_text["entity"]) + str(with_text["recall"][1:]).replace(
        "'zzbefore'", ""
    ).replace('"zzbefore"', "")
    (tmp_path / "away.md").rename(root / KEPT)
    again = move(root)
    assert again.silent and not again.folded
    _whole(root)


def test_the_text_alone_keeps_no_new_page_back(root: Path) -> None:
    move(root)
    (root / MOVED / GONE).unlink()
    with opened(root) as store:
        assert private_page_with(store, load_config(root), OTHER) is None


def test_a_second_fold_keeps_both_texts(root: Path, capsys: Any) -> None:
    move(root)
    first = (root / KEPT).read_text(encoding="utf-8")
    # The owner took the page back with its text, changed it and folded it again.
    stub = (root / MOVED / GONE).read_text(encoding="utf-8")
    (root / MOVED / GONE).unlink()
    (root / "wiki" / GONE).write_text(first.replace("zzbefore", "zzsecond"), encoding="utf-8")
    with opened(root) as store:
        undo = stash_page(store, root / "wiki" / GONE, None)
    old = parse_frontmatter(stub)[0]["fold_body_undo"]
    (root / "wiki" / GONE).write_text(stub.replace(old, undo), encoding="utf-8")
    assert not move(root).unfinished
    second = root / MOVED / f"_folded-{GONE.removesuffix('.md')}-2.md"
    assert (root / KEPT).read_text(encoding="utf-8") == first
    assert "zzsecond" in second.read_text(encoding="utf-8")
    capsys.readouterr()
    assert main(["decisions", "unfold", GONE, "--path", str(root)]) == 1
    said = capsys.readouterr().err
    assert f"_folded-{GONE}" in said and second.name in said


def test_a_move_stopped_after_the_arrival_keeps_the_text(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stop(*_: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(storage_move._RuledMover, "clean_up", stop)
        with pytest.raises(KeyboardInterrupt):
            move(root)
    report = move(root)
    assert not report.unfinished
    _whole(root)
    assert len(list((root / MOVED).glob("_folded-*"))) == 1


def test_the_undo_copy_stays_until_the_text_could_be_kept(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: Any) -> None:
        raise OSError("no space left")

    with monkeypatch.context() as patch:
        patch.setattr(storage_move._RuledMover, "_keep_folded_text", fail)
        report = move(root)
    assert any("before its fold" in line for line in report.unfinished)
    assert holding(tmp_path / "cache", "zzbefore")

    assert not move(root).unfinished
    _whole(root)
    assert not holding(tmp_path / "cache", "zzbefore")


def test_a_text_that_is_not_there_any_more_is_said(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(*_: Any, **__: Any) -> bytes:
        raise UndoError("purged")

    monkeypatch.setattr(storage_move, "read_undo", gone)
    report = move(root)
    assert any(GONE in line and "history of the wiki" in line for line in report.folded)
    assert (root / MOVED / GONE).is_file() and not (root / KEPT).exists()
