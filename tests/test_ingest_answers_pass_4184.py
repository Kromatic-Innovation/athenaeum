# SPDX-License-Identifier: Apache-2.0
"""One entity index per ``ingest-answers`` pass (athenaeum#4184)."""

from __future__ import annotations

import io
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from athenaeum import _cmd_pending, answers, corrections, pii_attribution, storage
from athenaeum.answers import IngestAnswersReport, ingest_answers
from athenaeum.cli import main
from athenaeum.corrections import compute_correction_id, render_correction_id_marker
from athenaeum.librarian import _run_correction_phase
from athenaeum.models import EntityIndex, parse_frontmatter
from athenaeum.registry import SOURCE_HANDLE_KEYS
from athenaeum.storage import (
    content_reader_for,
    entity_index_of,
    facade_for,
    load_entity_index,
)
from tests.test_corrections_pending_value_ref import SUBMITTER
from tests.test_corrections_pending_value_ref import _config as _vault_config
from tests.test_librarian_corrections import _batch

HANDLE_KEY = SOURCE_HANDLE_KEYS[0]
CORPUS = 30

CONFIG: dict[str, Any] = {
    "librarian": {
        "corrections": {
            "fields": {
                "current_title": {"shape": "scalar", "writers": ["svc"]},
                "aliases": {"shape": "list", "writers": ["svc"]},
            }
        }
    }
}


def _page(uid: str, name: str, extra: str = "") -> str:
    return f"---\nuid: {uid}\ntype: person\nname: {name}\n{extra}---\nBody of {name}.\n"


def _seed(root: Path, *, pages: int = CORPUS) -> Path:
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    (root / "raw").mkdir()
    for n in range(pages):
        (wiki / f"p{n}-person-{n}.md").write_text(
            _page(f"p{n}", f"Person Number{n}"), encoding="utf-8"
        )
    return wiki


def _block(n: int, target: dict[str, Any], *, field: str = "current_title",
           op: str = "set", value: str = "VP", answer: str = "ratify") -> str:
    cid = compute_correction_id(
        schema_version=1, target=target, op=op, field_name=field, value=value
    )
    return (
        f'## [2026-04-20] Entity: "Entity {n}" (from raw/corrections/b{n}.jsonl)\n'
        f"- [x] Apply correction {n}?\n"
        "**Conflict type**: field-correction\n"
        f"**Description**: Target: {json.dumps(target, sort_keys=True)}\n"
        f"Field: {field}\nOp: {op}\nValue: {value!r}\n"
        "Source: api:vendor\nReason: equal rank, undated\n"
        f"{render_correction_id_marker(cid)}\n"
        f"\n{answer}\n"
    )


def _pending(wiki: Path, blocks: list[str]) -> Path:
    path = wiki / "_pending_questions.md"
    path.write_text("# Pending Questions\n\n" + "\n---\n\n".join(blocks), encoding="utf-8")
    return path


def _run(root: Path, config: dict[str, Any] | None = None) -> IngestAnswersReport:
    cfg = config or CONFIG
    report = IngestAnswersReport()
    ingest_answers(
        root / "wiki" / "_pending_questions.md",
        facade_for(root, cfg),
        config=cfg,
        report=report,
    )
    return report


def _title(wiki: Path, n: int) -> str | None:
    meta, _ = parse_frontmatter(
        (wiki / f"p{n}-person-{n}.md").read_text(encoding="utf-8")
    )
    return meta.get("current_title")


class _Counts:
    """Index builds, child-index builds, and reads through the storage facade."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, io_counts: Any) -> None:
        self.index_builds = 0
        self.child_builds = 0
        self.indexed_pages = 0
        self._io = io_counts
        self._start = io_counts.counts["read"]
        real_build = EntityIndex.from_page_records.__func__
        real_child = pii_attribution._build_child_c_indexes

        def build(cls: Any, store: Any, records: Any, locator: Any, **kw: Any) -> Any:
            records = list(records)
            if len(records) > 1:
                self.index_builds += 1
            return real_build(cls, store, records, locator, **kw)

        real_record = EntityIndex.read_page_record

        def record(*args: Any, **kwargs: Any) -> Any:
            self.indexed_pages += 1
            return real_record(*args, **kwargs)

        monkeypatch.setattr(EntityIndex, "read_page_record", staticmethod(record))

        def child(*args: Any) -> Any:
            self.child_builds += 1
            return real_child(*args)

        monkeypatch.setattr(EntityIndex, "from_page_records", classmethod(build))
        monkeypatch.setattr(pii_attribution, "_build_child_c_indexes", child)

    @property
    def page_reads(self) -> int:
        return self._io.counts["read"] - self._start


class TestOneIndexPerPass:
    def test_three_applied_blocks_share_one_index_and_one_child_scan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, facade_io_counts: Any
    ) -> None:
        wiki = _seed(tmp_path)
        _pending(wiki, [_block(n, {"uid": f"p{n}"}) for n in range(3)])
        counts = _Counts(monkeypatch, facade_io_counts)

        report = _run(tmp_path)

        assert report.corrections_applied == 3
        assert [_title(wiki, n) for n in range(3)] == ["VP", "VP", "VP"]
        assert counts.index_builds == 1
        assert counts.child_builds == 1
        # The counter is not vacuous: one index build opens every page.
        assert counts.page_reads >= CORPUS

    @pytest.mark.parametrize("answer", ["reject", "maybe"])
    def test_no_ratified_block_builds_no_index(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, facade_io_counts: Any,
        answer: str,
    ) -> None:
        wiki = _seed(tmp_path)
        _pending(wiki, [_block(1, {"uid": "p1"}, answer=answer)])
        counts = _Counts(monkeypatch, facade_io_counts)

        _run(tmp_path)

        assert counts.index_builds == 0
        assert counts.child_builds == 0


def _superseded(wiki: Path, count: int) -> None:
    """Pages the ``gone`` targets name: superseded, so a correction stays held."""
    for n in range(count):
        (wiki / f"gone-{n}-page.md").write_text(
            _page(f"gone-{n}", f"Nobody Atall{n}", "superseded_by: nobody\n"), encoding="utf-8"
        )


def _gone_handle(n: int) -> dict[str, Any]:
    return {"type": "person", "handle": {HANDLE_KEY: f"gone-{n}"}}


@pytest.mark.parametrize(
    "target",
    [
        _gone_handle,
        lambda n: {"uid": f"gone-{n}"},
        lambda n: {"type": "person", "name": f"Nobody Atall{n}"},
    ],
    ids=["handle", "uid", "name"],
)
def test_held_blocks_cost_no_corpus_read_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, facade_io_counts: Any, target: Any
) -> None:
    reads = {}
    for held in (1, 10):
        root = tmp_path / f"held{held}"
        wiki = _seed(root)
        if "handle" not in target(0):
            _superseded(wiki, held)
        _pending(wiki, [_block(n, target(n)) for n in range(held)])
        with monkeypatch.context() as patched:
            counts = _Counts(patched, facade_io_counts)
            assert _run(root).held == held
            # A second pass retries the held blocks; same bound.
            assert _run(root).held == held
        reads[held] = counts.page_reads
        assert counts.child_builds == 0
        if "handle" in target(0):
            # The registry alone rules these out: no index, no page read.
            assert (counts.index_builds, counts.indexed_pages) == (0, 0)
        else:
            assert counts.index_builds == 2  # one per pass

    assert reads[10] - reads[1] < CORPUS


def test_held_handle_blocks_alone_build_no_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, facade_io_counts: Any
) -> None:
    wiki = _seed(tmp_path)
    pending = _pending(wiki, [_block(n, _gone_handle(n)) for n in range(4)])
    counts = _Counts(monkeypatch, facade_io_counts)

    _run(tmp_path)

    assert counts.index_builds == 0
    assert "ratified correction target no longer resolves to an existing page" in (
        pending.read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("shape", ["handle", "uid"])
def test_held_block_applies_on_the_first_pass_after_its_target_resolves(
    tmp_path: Path, shape: str
) -> None:
    wiki = _seed(tmp_path, pages=3)
    target = _gone_handle(1) if shape == "handle" else {"uid": "gone-1"}
    _pending(wiki, [_block(1, target)])
    if shape == "uid":
        (wiki / "p9-person-9.md").write_text(
            _page("gone-1", "Person Number9", "superseded_by: nobody\n"), encoding="utf-8"
        )
    assert _run(tmp_path).held == 1

    (wiki / "p9-person-9.md").write_text(
        _page("gone-1", "Person Number9"), encoding="utf-8"
    )
    if shape == "handle":
        (tmp_path / "registry.json").write_text(
            json.dumps({"entities": {"gone-1": {"handles": {HANDLE_KEY: "gone-1"}}}}),
            encoding="utf-8",
        )
    report = _run(tmp_path)

    assert report.corrections_applied == 1
    assert _title(wiki, 9) == "VP"


def test_a_later_block_resolves_against_an_earlier_blocks_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, facade_io_counts: Any
) -> None:
    wiki = _seed(tmp_path)
    by_alias = {"type": "person", "name": "Nickname Freshly"}
    _pending(
        wiki,
        [
            _block(0, {"uid": "p0"}),
            _block(1, {"uid": "p1"}, field="aliases", op="add", value="Nickname Freshly"),
            _block(2, by_alias, value="CTO"),
        ],
    )
    counts = _Counts(monkeypatch, facade_io_counts)

    report = _run(tmp_path)

    assert report.corrections_applied == 3
    assert _title(wiki, 1) == "CTO"
    # Rebuilt once, only because the second block changed a name the index holds.
    assert counts.index_builds == 2


def _fold_block(n: int, pair: str) -> str:
    return (
        f'## [2026-04-20] Entity: "Fold {n}" (from comparator:{pair})\n'
        f"- [x] Are these the same? ({n})\n"
        "**Conflict type**: duplicate\n"
        "**Description**: Proposed canonical side: a (x).\n"
        "\napprove\n"
    )


def test_fold_questions_list_the_wiki_once_per_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed: list[bool] = []
    real = _cmd_pending._page_names_by_id

    def counted(view: Any) -> Any:
        listed.append(True)
        return real(view)

    monkeypatch.setattr(_cmd_pending, "_page_names_by_id", counted)
    listings = {}
    for questions in (1, 3):
        root = tmp_path / f"folds{questions}"
        wiki = _seed(root, pages=4)
        # A canonical page with no name is held after both pages are found.
        for side in ("noname-a", "noname-b"):
            (wiki / f"{side}.md").write_text(f"---\nuid: {side}\n---\n", encoding="utf-8")
        pending = _pending(
            wiki, [_fold_block(n, "noname-a+noname-b") for n in range(questions)]
        )
        before = len(listed)
        assert main(["ingest-answers", "--path", str(root)]) == 0
        listings[questions] = len(listed) - before
        assert "no usable name" in pending.read_text(encoding="utf-8")

    assert listings == {1: 1, 3: 1}


@pytest.mark.parametrize("change", ["twin_deleted", "created", "created_nested"])
def test_fold_lookup_sees_pages_changed_after_the_listing(
    tmp_path: Path, change: str
) -> None:
    wiki = _seed(tmp_path, pages=2)
    (wiki / "sub").mkdir()
    (wiki / "Foo Bar.md").write_text(_page("f1", "Foo Bar"), encoding="utf-8")
    (wiki / "foo-bar.md").write_text(_page("f2", "Foo Bar Two"), encoding="utf-8")
    view = storage.dir_view(wiki)
    lookup = _cmd_pending._FoldPageLookup()
    assert lookup.name_of(view, "foo-bar") == "Foo Bar.md"
    assert lookup.name_of(view, "new-page") is None

    if change == "twin_deleted":
        (wiki / "Foo Bar.md").unlink()
        page_id, expected = "foo-bar", "foo-bar.md"
    else:
        expected = "New Page.md" if change == "created" else "sub/New Page.md"
        (wiki / expected).write_text(_page("n1", "New Page"), encoding="utf-8")
        page_id = "new-page"

    assert lookup.name_of(view, page_id) == expected


@pytest.mark.parametrize("outcome", ["folded", "refused", "held"])
def test_every_fold_applier_call_drops_the_shared_index(
    tmp_path: Path, outcome: str
) -> None:
    """A fold can re-alias a page and then report any outcome."""
    wiki = _seed(tmp_path)
    by_alias = {"type": "person", "name": "Folded Away"}
    _pending(
        wiki,
        [
            _block(0, {"uid": "p0"}),
            _fold_block(1, "p1-person-1+p2-person-2"),
            _block(1, by_alias, value="CTO"),
        ],
    )

    def fold(_pq: Any) -> tuple[str, str]:
        (wiki / "p1-person-1.md").write_text(
            _page("p1", "Person Number1", "aliases:\n- Folded Away\n"), encoding="utf-8"
        )
        return outcome, "partly written"

    ingest_answers(
        wiki / "_pending_questions.md",
        facade_for(tmp_path, CONFIG),
        config=CONFIG,
        fold_applier=fold,
    )

    assert _title(wiki, 1) == "CTO"


_FREE_TEXT = (
    '## [2026-04-20] Entity: "Person Number5" (from {ref})\n'
    "- [x] Which is right?\n"
    "**Conflict type**: principled\n"
    "**Description**: Conflicting info.\n"
    "\nThe second statement is right.\n"
)


def test_a_write_back_that_fails_part_way_drops_the_shared_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_writeback_source`` returns 0 when it raises after writing."""
    root = tmp_path / "kb"
    wiki = _seed(root)
    page = wiki / "p5-person-5.md"
    by_alias = {"type": "person", "name": "Written Then Raised"}
    pending = _pending(
        wiki,
        [
            _block(0, {"uid": "p0"}),
            _FREE_TEXT.format(ref=page.name),
            _block(1, by_alias, value="CTO"),
        ],
    )

    def writeback(*_args: Any, **_kwargs: Any) -> int:
        page.write_text(
            _page("p5", "Person Number5", "aliases:\n- Written Then Raised\n"),
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(answers, "_writeback_source", writeback)

    ingest_answers(pending, facade_for(root, CONFIG), config=CONFIG)

    assert _title(wiki, 5) == "CTO"


def test_a_correction_in_a_pending_file_outside_the_store_is_held(tmp_path: Path) -> None:
    """An answer never lands in a wiki its question file is no part of (athenaeum#3919)."""
    root = tmp_path / "kb"
    wiki = _seed(root, pages=3)
    folder = tmp_path / "loose"
    folder.mkdir()
    pending = _pending(folder, [_block(1, {"uid": "p1"})])
    before = {path.name: path.read_bytes() for path in wiki.rglob("*") if path.is_file()}

    report = IngestAnswersReport()
    ingest_answers(pending, facade_for(root, CONFIG), config=CONFIG, report=report)

    assert (report.held, report.corrections_applied, report.files_written) == (1, 0, 0)
    after = {path.name: path.read_bytes() for path in wiki.rglob("*") if path.is_file()}
    assert after == before
    text = pending.read_text(encoding="utf-8")
    for kept in ('## [2026-04-20] Entity: "Entity 1"', "- [x] Apply correction 1?", "ratify"):
        assert kept in text
    assert str(folder) in text  # the recorded reason names the folder


_TARGET_TABLE: list[Any] = [
    None,
    {},
    "p1",
    {"uid": "p1"},
    {"uid": "gone"},
    {"uid": ""},
    {"uid": 7},
    {"type": "person", "name": "Person Number1"},
    {"type": "person", "name": "Nobody"},
    {"name": "Person Number1"},
    {"type": "person", "handle": {}},
    {"type": "person", "handle": "x"},
    {"type": "person", "handle": {HANDLE_KEY: "plain"}},
    {"type": "person", "handle": {HANDLE_KEY: " plain "}},
    {"type": "person", "handle": {HANDLE_KEY: "pad "}},
    {"type": "person", "handle": {HANDLE_KEY: "pad"}},
    {"type": "person", "handle": {HANDLE_KEY: "listed"}},
    {"type": "person", "handle": {HANDLE_KEY: "twice"}},
    {"type": "person", "handle": {HANDLE_KEY: "nobody"}},
    {"type": "person", "handle": {HANDLE_KEY: ""}},
    {"type": "person", "handle": {HANDLE_KEY: "   "}},
    {"type": "person", "handle": {HANDLE_KEY: 7}},
    {"type": "company", "handle": {HANDLE_KEY: "plain"}},
    {"handle": {HANDLE_KEY: "plain"}},
    {"type": "person", "handle": {"unknown_key": "plain"}},
    {"type": "person", "handle": {HANDLE_KEY: "plain", "unknown_key": "x"}},
    {"type": "person", "handle": {"email": "someone@example.org"}},
]

_REGISTRY = {
    "p1": {"handles": {HANDLE_KEY: "plain"}},
    "p2": {"handles": {HANDLE_KEY: "pad "}},
    "p3": {"handles": {HANDLE_KEY: ["listed", "twice"]}},
    "p4": {"handles": {HANDLE_KEY: "twice"}},
}


@pytest.mark.parametrize("target", _TARGET_TABLE, ids=repr)
def test_no_index_needed_only_when_the_full_index_resolves_the_same(
    tmp_path: Path, target: Any
) -> None:
    wiki = _seed(tmp_path, pages=5)
    store = facade_for(tmp_path, {})
    full = load_entity_index(store, reader=content_reader_for(tmp_path, {}))
    assert full.get_by_uid("p2") == wiki / "p2-person-2.md"
    if corrections.target_needs_index(target, _REGISTRY):
        return
    answers_of = [
        corrections.resolve_target_for_apply(
            target, index=index, registry_entities=_REGISTRY, store=store, config={}
        )
        for index in (full, entity_index_of(store))
    ]
    assert answers_of[0] == answers_of[1]
    assert answers_of[0].kind != "existing"


def test_a_padded_handle_still_applies(tmp_path: Path) -> None:
    wiki = _seed(tmp_path, pages=3)
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"p1": {"handles": {HANDLE_KEY: "pad "}}}}), encoding="utf-8"
    )
    _pending(wiki, [_block(1, {"type": "person", "handle": {HANDLE_KEY: "pad "}})])

    assert _run(tmp_path).corrections_applied == 1
    assert _title(wiki, 1) == "VP"


class TestProgress:
    def test_a_line_at_least_once_a_minute(self) -> None:
        now = [0.0]
        stream = io.StringIO()
        progress = _cmd_pending._PassProgress(stream, clock=lambda: now[0])
        progress.phase("answered questions")
        lines_at = []
        for _ in range(400):
            now[0] += 1.0
            before = stream.getvalue()
            progress.tick()
            if stream.getvalue() != before:
                lines_at.append(now[0])

        gaps = [b - a for a, b in zip([0.0, *lines_at], lines_at)]
        assert gaps and max(gaps) <= 60
        assert "answered questions" in stream.getvalue()

    def test_heartbeat_thread_ticks_until_stopped(self) -> None:
        now = [0.0]
        stream = io.StringIO()
        seen = threading.Event()

        def wait(_seconds: float) -> bool:
            now[0] += 61.0
            if "still working" in stream.getvalue():
                seen.set()
                return True
            return False

        progress = _cmd_pending._PassProgress(stream, clock=lambda: now[0], wait=wait)
        progress.phase("answered questions")
        progress.start()
        assert seen.wait(timeout=10)
        progress.stop()

    def test_summary_reports_phase_timing_and_quiet_stays_silent(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        wiki = _seed(tmp_path, pages=2)
        _pending(wiki, [_block(0, {"uid": "p0"}, answer="reject")])
        started: list[bool] = []
        monkeypatch.setattr(
            _cmd_pending._PassProgress, "start", lambda self: started.append(True)
        )

        assert main(["ingest-answers", "--path", str(tmp_path), "--quiet"]) == 0
        assert started == []
        out = capsys.readouterr().out
        assert "Timing: decision answers " in out
        assert "answered questions " in out

        assert main(["ingest-answers", "--path", str(tmp_path)]) == 0
        assert started == [True]


class TestPendingVaultValue:
    """Blocks whose value sits on a vault record (athenaeum#3180)."""

    @pytest.mark.parametrize("answer", ["ratify", "reject"])
    def test_index_builds_per_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, facade_io_counts: Any,
        answer: str,
    ) -> None:
        cfg = _vault_config()
        wiki = _seed(tmp_path)
        (tmp_path / "vault").mkdir()
        for n in range(3):
            (tmp_path / "vault" / f"p{n}.md").write_text(
                f"---\nuid: p{n}\ncurrent_title: CTO\n"
                "field_sources:\n  current_title: 'api:apollo'\n---\n",
                encoding="utf-8",
            )
            batch = tmp_path / "raw" / SUBMITTER
            batch.mkdir(parents=True, exist_ok=True)
            (batch / f"20260420T03000{n}Z-1a2b3c4{n}.jsonl").write_text(
                _batch(
                    {
                        "record": "correction",
                        "target": {"uid": f"p{n}"},
                        "op": "set",
                        "field": "current_title",
                        "value": f"VP{n}",
                        "source": "api:enrichment-vendor",
                        "observed_at": "2026-08-06T05:58:40Z",
                    },
                    submitter=SUBMITTER,
                ),
                encoding="utf-8",
            )
        from tests.test_librarian_corrections import _make_ctx

        _run_correction_phase(_make_ctx(tmp_path, cfg))
        pending = wiki / "_pending_questions.md"
        text = pending.read_text(encoding="utf-8")
        assert text.count("vault:") >= 3
        pending.write_text(
            text.replace("- [ ]", "- [x]").replace(
                "**Description**", f"{answer}\n**Description**"
            ),
            encoding="utf-8",
        )
        counts = _Counts(monkeypatch, facade_io_counts)

        report = _run(tmp_path, cfg)

        if answer == "ratify":
            assert report.corrections_applied == 3
            assert counts.index_builds == 1
        else:
            assert report.corrections_rejected == 3
            assert counts.index_builds == 0


def test_a_later_block_sees_the_contact_record_an_earlier_block_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, facade_io_counts: Any
) -> None:
    """One attribution context per pass still sees this pass's own routed writes."""
    cfg = _vault_config()
    cfg["librarian"]["corrections"]["fields"]["emails"] = {
        "shape": "list",
        "writers": [SUBMITTER],
    }
    cfg["librarian"]["attribution"] = {"mode": "enforce"}
    wiki = _seed(tmp_path)
    (tmp_path / "vault").mkdir()
    address = "shared.address@example.org"
    pending = _pending(
        wiki,
        [
            _block(n, {"uid": f"p{n}"}, field="emails", op="add", value=address)
            for n in range(2)
        ],
    )
    counts = _Counts(monkeypatch, facade_io_counts)

    report = _run(tmp_path, cfg)

    assert (report.corrections_applied, report.held) == (1, 1)
    assert "attribution-suspect" in pending.read_text(encoding="utf-8")
    assert counts.index_builds == 1 and counts.child_builds == 1


def test_a_write_back_into_the_wiki_drops_the_shared_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, facade_io_counts: Any
) -> None:
    wiki = _seed(tmp_path)
    free_text = (
        '## [2026-04-20] Entity: "Person Number5" (from p5-person-5.md)\n'
        "- [x] Which is right?\n"
        "**Conflict type**: principled\n"
        "**Description**: Conflicting info.\n"
        "\nThe second statement is right.\n"
    )
    _pending(wiki, [_block(0, {"uid": "p0"}), free_text, _block(1, {"uid": "p1"})])
    counts = _Counts(monkeypatch, facade_io_counts)

    report = _run(tmp_path)

    assert report.corrections_applied == 2 and report.files_written == 1
    assert counts.index_builds == 2
