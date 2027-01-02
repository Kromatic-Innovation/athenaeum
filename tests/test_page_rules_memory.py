"""Memory files where a privacy rule picks whole pages (athenaeum#4486).

A memory file no rule picks is screened and committed as in a store without such a rule. One
a rule picks is compiled into no page and committed nowhere.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import sensitivity
from athenaeum.doctor import check_held_notes
from athenaeum.intake import discover_auto_memory_files
from athenaeum.merge import merge_clusters_to_wiki
from athenaeum.storage import load_config
from tests.privacy_support import (
    COMPANY_PAGE,
    LIVE_AND_BATCH,
    Model,
    compile_store,
    once_each,
    opened,
    seed,
)
from tests.test_3178_raw_screen_hold import DISCARDED, ROUTED, _TokenRecognizer
from tests.test_page_rules import LABEL_RULE, config, git, holding

TYPE_RULE = {"name": "people", "select": {"page_type": "person"}, "to": {"store": "vault"}}
WHOLE_ROUTE = {"page_type": "client", "to": ["vault"]}
SAID = "zzmemorytext"
#: The two ways a memory file says what kind it is.
KINDS = {"type": "type: feedback", "metadata": "metadata:\n  type: feedback"}


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    known = dict(sensitivity._REGISTERED_RECOGNIZERS)
    monkeypatch.setattr(sensitivity, "_REGISTERED_RECOGNIZERS", known)
    sensitivity.register_recognizer(_TokenRecognizer(), replace=True)


def _config(*rules: dict[str, Any], routes: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    values = [
        {"sensitivity_class": "pii", "to": ["vault"]},
        {"sensitivity_class": "tokenish", "to": []},
    ]
    cfg = config(*rules, history="git", routes=[*values, *routes])
    token = {"recognizers": [_TokenRecognizer.name], "read_policy": {"access": "confidential"}}
    cfg["sensitivity"] = {"routing": {"enabled": True}, "classes": {"tokenish": token}}
    return cfg


def _store(at: Path, cfg: dict[str, Any], *kinds: str) -> Path:
    """A store in git with one memory file for each of *kinds*, its frontmatter lines."""
    root = seed(at, cfg)
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "start")
    folder = root / "raw" / "auto-memory" / "scope"
    folder.mkdir(parents=True)
    for i, lines in enumerate(kinds):
        (folder / f"feedback_{i}.md").write_text(
            f"---\nname: Kettle\ndescription: d\n{lines}\noriginSessionId: s{i}\n---\n\n"
            f"{SAID}. Token {DISCARDED} and mail {ROUTED} here.\n",
            encoding="utf-8",
        )
    return root


def _set(root: Path, cfg: dict[str, Any]) -> None:
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")


def _committed(root: Path, text: str, *where: str) -> bool:
    return bool(git(root, "log", "--all", "--format=%h", "-S", text, "--", *where).strip())


def _memory_pages(root: Path) -> list[Path]:
    return list((root / "wiki").glob("auto-*.md"))


def _half(*axes: dict[str, Any]) -> list[Any]:
    """Half of the product of *axes* of two values each (``{id: value}``): the cases where an
    even number of second values is chosen. Every two values of different axes are together in
    one of them, and with four axes every three."""
    rows: list[Any] = [((), ())]
    for axis in axes:
        rows = [
            ((*at, i), (*ids, name)) for at, ids in rows for i, name in enumerate(axis)
        ]
    return [
        pytest.param(*(axis[name] for axis, name in zip(axes, ids, strict=True)), id="-".join(ids))
        for at, ids in rows
        if sum(at) % 2 == 0
    ]


_SENT = {"live": False, "batch": True}


@pytest.mark.parametrize(
    ("routes", "kind", "batch"),
    _half({"values": (), "whole-type": (WHOLE_ROUTE,)}, {kind: kind for kind in KINDS}, _SENT),
)
def test_a_memory_file_no_rule_picks_is_treated_as_without_page_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    routes: tuple[dict[str, Any], ...],
    kind: str,
    batch: bool,
) -> None:
    found = []
    for name, chosen in (("none", ()), ("label", (LABEL_RULE,)), ("type", (TYPE_RULE,))):
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / f"cache-{name}"))
        cfg = _config(*chosen, routes=routes)
        root = _store(tmp_path / name / "k", cfg, KINDS[kind], KINDS[kind])
        for _ in range(2):
            assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
        # A value that is stored nowhere, or in a vault only, is in no commit.
        assert not _committed(root, DISCARDED, "raw", "wiki")
        assert not _committed(root, ROUTED, "raw", "wiki")
        own = git(root, "log", "--all", "--format=%h", "--", "raw/_librarian-clusters.jsonl")
        found.append((_committed(root, SAID, "raw"), len(_memory_pages(root)), own != ""))
    # Also where a route sends a whole type away and the file names no page type
    # (athenaeum#3174): what it says goes into a page of its own kind.
    assert found == [(True, 1, True)] * 3


PICKED = {
    "label": (LABEL_RULE, "type: feedback\naccess: personal"),
    "label-metadata": (LABEL_RULE, "metadata:\n  type: feedback\naccess: personal"),
    # A line YAML cannot read does not hide the label.
    "label-list-broken-yaml": (
        LABEL_RULE,
        "type: feedback\nnote: a: b\naccess:\n  - personal",
    ),
    "label-broken-yaml": (LABEL_RULE, "type: feedback\nnote: a: b\naccess: personal"),
    "type": ({**TYPE_RULE, "select": {"page_type": "feedback"}}, KINDS["type"]),
    "metadata-type": ({**TYPE_RULE, "select": {"page_type": "feedback"}}, KINDS["metadata"]),
}


@pytest.mark.parametrize("to", [["vault"], []], ids=["vault", "nowhere"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_memory_file_of_a_routed_type_is_in_no_page_and_no_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, to: list[str]
) -> None:
    """athenaeum#3174: a memory page is public, so it quotes no file of such a type."""
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    cfg = _config(routes=({"page_type": "feedback", "to": to},))
    root = _store(tmp_path / "k", cfg, KINDS[kind], KINDS[kind])
    for _ in range(2):
        assert compile_store(root, Model({}), monkeypatch) == 0
    assert _memory_pages(root) == []
    assert not _committed(root, SAID) and not _committed(root, DISCARDED)


@once_each(how=list(PICKED), batch=LIVE_AND_BATCH)
def test_a_memory_file_a_rule_picks_is_in_no_page_and_no_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, batch: bool
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    rule, lines = PICKED[how]
    root = _store(tmp_path / "k", _config(rule), lines, lines)
    for _ in range(2):
        assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    assert {name.split("/")[0] for name in holding(root, SAID)} == {"raw"}
    assert not _committed(root, SAID) and not _committed(root, DISCARDED)
    assert holding(root, DISCARDED) == set()  # stored nowhere, as its own rule says
    with opened(root) as store:
        told = check_held_notes(store, load_config(root), root / "wiki")
    assert told.status == "warn" and "2 memory file(s) that a privacy rule picks" in told.detail


REPORT = "raw/_librarian-clusters.jsonl"


@pytest.mark.parametrize(
    ("before", "all_picked", "groups", "batch"),
    _half(
        {"rule-first": False, "report-first": True},
        {"one-of-two": False, "both": True},
        {"one-group": 1, "two-groups": 2},
        _SENT,
    ),
)
def test_the_committed_report_names_no_picked_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: bool,
    all_picked: bool,
    groups: int,
    batch: bool,
) -> None:
    """The report of the clusters is committed, and a file name can say what a note is about."""
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))

    def chosen(*rules: dict[str, Any]) -> dict[str, Any]:
        # The threshold alone decides the groups, whatever model there is: every pair is at
        # least this alike, or none is. A file is kept when it is all in its page, so that its
        # label can still be read.
        alike = 0.0 if groups == 1 else 2.0
        return {**_config(*rules), "librarian": {"cluster_threshold": alike, "retire": False}}

    private = "type: feedback\naccess: personal"
    other = private if all_picked else KINDS["type"]
    root = _store(tmp_path / "k", chosen(*(() if before else (LABEL_RULE,))), other, private)
    folder = root / "raw" / "auto-memory" / "scope"
    kept = folder / "feedback_zzgarden.md"
    (folder / "feedback_1.md").rename(kept)
    kept.write_text(kept.read_text(encoding="utf-8") + "zzonlyhere\n", encoding="utf-8")
    old: set[Path] = set()
    if before:
        assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
        assert "zzgarden" in (root / REPORT).read_text(encoding="utf-8")
        old = set(_memory_pages(root))
        assert len(old) == groups
        _set(root, chosen(LABEL_RULE))
    was = {page: page.read_bytes() for page in old}
    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    if before or not all_picked:
        assert "zzgarden" not in (root / REPORT).read_text(encoding="utf-8")
        assert "zzgarden" not in git(root, "show", f"HEAD:{REPORT}")
    # No page is deleted. One from before the rule keeps its text, as the guide says.
    now = set(_memory_pages(root))
    assert old <= now
    fresh = [page for page in now if page.read_bytes() != was.get(page)]
    assert not [page for page in fresh if "zzonlyhere" in page.read_text(encoding="utf-8")]
    assert not [page for page in fresh if "zzgarden" in page.name]
    says = [page for page in now if SAID in page.read_text(encoding="utf-8")]
    assert bool(says) is (before or not all_picked)
    if not before:
        # The private record of a value names the file it came from; it is where the rest is.
        elsewhere = {name for name in holding(root, "zzgarden") if not name.startswith("vault/")}
        assert elsewhere == set()
        found = ("log", "--all", "--format=%h", "-S", "zzgarden", "--", ".", ":(exclude)vault")
        assert git(root, *found) == ""
        assert "zzgarden" not in git(root, "log", "--all", "--name-only")


def test_one_of_two_like_memories_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    private = "type: feedback\naccess: personal"
    root = _store(tmp_path / "k", _config(LABEL_RULE), KINDS["type"], private)
    kept = root / "raw" / "auto-memory" / "scope" / "feedback_1.md"
    kept.write_text(kept.read_text(encoding="utf-8") + "zzonlyhere\n", encoding="utf-8")
    assert compile_store(root, Model({}), monkeypatch) == 0
    (made,) = _memory_pages(root)
    assert SAID in made.read_text(encoding="utf-8")
    assert {name.split("/")[0] for name in holding(root, "zzonlyhere")} == {"raw"}
    assert not _committed(root, "zzonlyhere")


def test_a_cluster_made_before_the_rule_brings_no_picked_memory_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    private = "type: feedback\naccess: personal"
    root = _store(tmp_path / "k", _config(), private, private)
    assert compile_store(root, Model({}), monkeypatch) == 0
    (made,) = _memory_pages(root)
    made.unlink()
    _set(root, _config(LABEL_RULE))
    with opened(root) as store:
        found = discover_auto_memory_files(store, load_config(root), reader=store.content_reader())
        assert found == []
        assert merge_clusters_to_wiki(store, config=load_config(root)) == []
    assert _memory_pages(root) == [] and (root / "wiki" / COMPANY_PAGE).is_file()


def test_what_waited_is_committed_when_the_rule_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _store(tmp_path / "k", _config(LABEL_RULE), PICKED["label"][1])
    assert compile_store(root, Model({}), monkeypatch) == 0
    assert not _committed(root, SAID)
    _set(root, _config())
    assert compile_store(root, Model({}), monkeypatch) == 0
    assert _committed(root, SAID, "raw") and len(_memory_pages(root)) == 1
    assert not _committed(root, DISCARDED)
