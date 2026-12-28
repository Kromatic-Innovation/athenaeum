# SPDX-License-Identifier: Apache-2.0
"""``dedupe persons --apply`` repoints the links of all its pairs in one pass (athenaeum#4441)."""

from __future__ import annotations

import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import dedupe
from athenaeum.dedupe import DuplicatePair, MergeReport, merge_duplicate_persons, pairs_to_yaml
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage import AccessDenied, facade_for, wiki_dir

A, B, C, D, E, F = (f"{letter * 4}{n}111" for n, letter in enumerate("abcdef", 1))
#: The file name of a page, for the pages whose name does not carry the uid.
PLAIN = {C: "ada-stone", D: "ada-b-stone"}


def _stem(uid: str) -> str:
    return PLAIN.get(uid, f"{uid}-ada")


def _person(root: Path, uid: str, body: str = "Notes.", **meta: Any) -> Path:
    path = root / "wiki" / f"{_stem(uid)}.md"
    front = {"uid": uid, "type": "person", "name": "Ada Stone", "apollo_id": "z", **meta}
    path.write_text(render_frontmatter(front) + f"\n{body}\n", "utf-8")
    return path


def _links(*uids: str) -> str:
    """Every way a page can mention each of *uids*."""
    return "\n".join(
        f"[[{u}]] [[{u}|Ada]] {u} [[{_stem(u)}]] [[{_stem(u)}#Jobs]] [Ada]({_stem(u)}.md)"
        for u in uids
    )


def _pair(canonical: str, absorbed: str) -> DuplicatePair:
    pages = (f"{_stem(canonical)}.md", f"{_stem(absorbed)}.md")
    return DuplicatePair(canonical, absorbed, "apollo_id", "HIGH", *pages)


def _run(root: Path, pairs: list[DuplicatePair], apply: bool = True) -> MergeReport:
    return merge_duplicate_persons(pairs, apply=apply, store=facade_for(root))


def _pages(root: Path) -> dict[str, str]:
    return {p.name: p.read_text("utf-8") for p in (root / "wiki").glob("*.md")}


@pytest.fixture
def make_root(tmp_path: Path) -> Any:
    """A store with six pages of one person, which mention each other, and other pages."""

    def make(name: str = "store") -> Path:
        root = tmp_path / name
        (root / "wiki").mkdir(parents=True)
        everyone = (A, B, C, D, E, F)
        for n, uid in enumerate(everyone):
            others = everyone[n + 1 :] + everyone[:n]
            _person(root, uid, _links(*others), mentioned=list(others))
        for uid in everyone:
            (root / "wiki" / f"note-{uid[0]}.md").write_text(_links(uid) + "\n", "utf-8")
        (root / "wiki" / "all.md").write_text(_links(*everyone) + "\n", "utf-8")
        (root / "wiki" / "nobody.md").write_text("No person here.\n", "utf-8")
        (root / "wiki" / "_archive.md").write_text(_links(*everyone) + "\n", "utf-8")
        return root

    return make


@pytest.fixture
def root(make_root: Any) -> Path:
    return make_root()


def _count_reads(patch: pytest.MonkeyPatch) -> Counter[str]:
    reads: Counter[str] = Counter()
    real = wiki_dir._Pages.read

    def read(self: Any, name: str, *args: Any, **kwargs: Any) -> Any:
        reads[name] += 1
        return real(self, name, *args, **kwargs)

    patch.setattr(wiki_dir._Pages, "read", read)
    return reads


@pytest.mark.parametrize("apply", [True, False])
def test_an_unrelated_page_is_read_as_often_for_five_pairs_as_for_one(
    make_root: Any, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    pairs = [_pair(A, uid) for uid in (B, C, D, E, F)]
    seen = []
    for name, some in (("one", pairs[:1]), ("five", pairs)):
        root = make_root(name)
        with monkeypatch.context() as patch:
            reads = _count_reads(patch)
            assert _run(root, some, apply).merged == len(some)
        seen.append([reads[page] for page in ("nobody.md", "all.md", "note-f.md")])
    assert seen == [[1, 1, 1], [1, 1, 1]]


def test_the_store_link_guard_does_not_read_the_wiki_for_every_pair(
    make_root: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a surface that is not the most private one, the guard needs an index."""
    from athenaeum import store_links

    built = []
    real = store_links.load_entity_index
    monkeypatch.setattr(
        store_links, "load_entity_index", lambda *a, **kw: built.append(1) or real(*a, **kw)
    )
    root = make_root()
    config = {
        "storage": {
            "history": "none",
            "adapters": {
                "team": {
                    "backing_store": "markdown",
                    "surface_root": "team",
                    "visibility": 1,
                    "corpus_policy": {"embedded": True},
                }
            },
        }
    }
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), "utf-8")
    (root / "team").mkdir()
    private = "9999aaaa"
    _person(root, private, "Private.")
    for uid in (A, B, C, D, E):
        page = _person(root, uid, f"[[{private}]]" if uid == E else "Notes.")
        page.rename(root / "team" / page.name)
    pairs = [_pair(A, uid) for uid in (B, C, D, E)]
    for pair in pairs:
        pair.canonical_path = str(root / "team" / pair.canonical_path)
        pair.absorbed_path = str(root / "team" / pair.absorbed_path)
    report = _run(root, pairs)
    assert built == [1]
    # And it still judges: E links to a page on the more private surface.
    assert report.merged == 3
    assert len(report.errors) == 1 and "more private" in report.errors[0]


CHAIN = [(A, B), (C, A)]
REPORTS = [
    pytest.param([(A, B)], id="one"),
    pytest.param([(A, B), (C, D), (E, F)], id="separate"),
    pytest.param([(A, B), (A, C), (A, D)], id="one-survivor"),
    pytest.param(CHAIN, id="chain"),
    pytest.param([(A, B), (C, A), (D, C), (E, D), (F, E)], id="long-chain"),
    pytest.param([(A, B), (D, E), (C, A), (C, D), (F, C)], id="tree"),
]


@pytest.mark.parametrize("report", REPORTS)
def test_the_pages_are_those_of_a_sweep_after_every_pair(make_root: Any, report: list) -> None:
    """Applied one at a time, each pair has a sweep of its own."""
    pairs = [_pair(*uids) for uids in report]
    single, together = make_root("single"), make_root("together")
    one_by_one = [_run(single, [pair]) for pair in pairs]
    at_once = _run(together, pairs)

    assert _pages(together) == _pages(single)
    assert (at_once.merged, at_once.errors) == (len(pairs), [])
    assert at_once.references_rewritten == sum(r.references_rewritten for r in one_by_one)
    absorbed = {uid for _, uid in report}
    for page in ("all.md", *(f"note-{uid[0]}.md" for uid in absorbed)):
        text = _pages(together)[page]
        assert not [uid for uid in absorbed if uid in text or f"[[{_stem(uid)}" in text]


@pytest.mark.parametrize("report", REPORTS)
def test_a_dry_run_reports_what_the_real_run_does(make_root: Any, report: list) -> None:
    root = make_root()
    pairs = [_pair(*uids) for uids in report]
    before = _pages(root)
    dry = _run(root, pairs, apply=False)
    assert _pages(root) == before
    real = _run(root, pairs)
    assert real.references_rewritten > 0
    assert {**vars(dry), "dry_run": False} == vars(real)


def test_a_chain_ends_on_the_last_page(root: Path) -> None:
    assert _run(root, [_pair(*uids) for uids in CHAIN]).merged == 2
    pages = _pages(root)
    assert pages["note-b.md"] == pages["note-a.md"] == pages["note-c.md"]
    # The survivor still says whom it took in.
    meta, body = parse_frontmatter(pages[f"{_stem(C)}.md"])
    assert set(meta["merged_from"]) >= {A}
    assert f"## Merged from {A}" in body and f"## Merged from {B}" in body


class TestStopped:
    """A run that stops before the sweep, and the same report applied again."""

    def _stop(self, root: Path, pairs: list, after: int, patch: pytest.MonkeyPatch) -> None:
        """Merge the first *after* pairs, then stop as Ctrl-C does."""
        real, calls = dedupe._perform_merge, []

        def merge(*args: Any, **kwargs: Any) -> str:
            calls.append(1)
            if len(calls) > after:
                raise KeyboardInterrupt
            return real(*args, **kwargs)

        def sweep(*args: Any, **kwargs: Any) -> int:
            raise KeyboardInterrupt

        with patch.context() as p:
            p.setattr(dedupe, "_perform_merge", merge)
            p.setattr(dedupe._MergeRun, "sweep_all", sweep)
            with pytest.raises(KeyboardInterrupt):
                _run(root, pairs)

    @pytest.mark.parametrize("report", REPORTS)
    def test_the_same_report_finishes_it(
        self, make_root: Any, monkeypatch: pytest.MonkeyPatch, report: list
    ) -> None:
        pairs = [_pair(*uids) for uids in report]
        whole = make_root("whole")
        _run(whole, pairs)
        for after in range(1, len(pairs) + 1):
            root = make_root(f"stopped-{after}")
            self._stop(root, pairs, after, monkeypatch)
            first = report[0][1]
            assert first in _pages(root)["all.md"]

            again = _run(root, pairs)
            assert (again.already_merged, again.merged) == (after, len(pairs) - after)
            assert again.references_rewritten > 0
            assert (again.stale, again.errors) == ([], [])
            assert _pages(root) == _pages(whole)
            assert _run(root, pairs).references_rewritten == 0

    def test_the_command_says_what_it_finished(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum.cli import main

        pairs = [_pair(A, B)]
        self._stop(root, pairs, 1, monkeypatch)
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        for argv in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "store"]):
            subprocess.run(["git", *who, *argv], cwd=root, check=True, capture_output=True)
        report = root.parent / "pairs.yaml"
        report.write_text(pairs_to_yaml(pairs), "utf-8")
        argv = ["dedupe", "persons", "--apply", "--from", str(report)]
        assert main([*argv, "--knowledge-root", str(root)]) == 0
        out = capsys.readouterr().out
        assert "merged=0 already_merged=1 " in out
        assert "references_rewritten=0" not in out

    def test_a_refusal_leaves_no_link_to_a_page_already_merged(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The refusal can be there on every run, so the links cannot wait for the next."""
        real = wiki_dir._Pages.delete

        def delete(self: Any, name: str, *args: Any, **kwargs: Any) -> Any:
            if name == f"{_stem(D)}.md":
                raise AccessDenied("delete", "wiki", "refused for the test")
            return real(self, name, *args, **kwargs)

        monkeypatch.setattr(wiki_dir._Pages, "delete", delete)
        with pytest.raises(AccessDenied):
            _run(root, [_pair(A, B), _pair(C, D)])
        assert B not in _pages(root)["all.md"]


def _write_meanwhile(patch: pytest.MonkeyPatch, page: Path, line: str, times: int) -> None:
    """Another writer appends *line* to *page* just before the first *times* writes of it."""
    real, calls = wiki_dir._Pages.put, []

    def put(self: Any, name: str, *args: Any, **kwargs: Any) -> Any:
        if name == page.name and len(calls) < times:
            calls.append(1)
            with page.open("a", encoding="utf-8") as handle:
                handle.write(line)
        return real(self, name, *args, **kwargs)

    patch.setattr(wiki_dir._Pages, "put", put)


def test_a_change_during_the_sweep_is_kept_and_repointed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_meanwhile(monkeypatch, root / "wiki" / "all.md", f"Later: [[{B}]]\n", times=1)
    report = _run(root, [_pair(*uids) for uids in CHAIN])
    text = _pages(root)["all.md"]
    assert report.errors == []
    assert text.endswith(f"Later: [[{C}]]\n")
    assert A not in text and B not in text


def test_a_page_that_never_settles_does_not_stop_the_sweep(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pairs = [_pair(A, B), _pair(C, D)]
    with monkeypatch.context() as patch:
        _write_meanwhile(patch, root / "wiki" / "all.md", "again\n", times=99)
        report = _run(root, pairs)
    assert report.merged == 2
    assert len(report.errors) == 1 and "all.md" in report.errors[0]
    pages = _pages(root)
    assert B in pages["all.md"]
    assert B not in pages["note-b.md"] and D not in pages["note-d.md"]
    # The next run of the report rewrites it.
    assert _run(root, pairs).errors == []
    assert B not in _pages(root)["all.md"]
