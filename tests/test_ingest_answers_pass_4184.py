# SPDX-License-Identifier: Apache-2.0
"""One entity index per ``ingest-answers`` pass (athenaeum#4184)."""

from __future__ import annotations

import io
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from athenaeum import _cmd_pending, pii_attribution, storage
from athenaeum.answers import IngestAnswersReport, ingest_answers
from athenaeum.cli import main
from athenaeum.corrections import compute_correction_id, render_correction_id_marker
from athenaeum.librarian import _run_correction_phase
from athenaeum.models import EntityIndex, parse_frontmatter
from athenaeum.registry import SOURCE_HANDLE_KEYS
from athenaeum.storage import facade_for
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
        self._io = io_counts
        self._start = io_counts.counts["read"]
        real_build = EntityIndex.from_page_records.__func__
        real_child = pii_attribution._build_child_c_indexes

        def build(cls: Any, store: Any, records: Any, locator: Any, **kw: Any) -> Any:
            records = list(records)
            if len(records) > 1:
                self.index_builds += 1
            return real_build(cls, store, records, locator, **kw)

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
        _pending(wiki, [_block(n, target(n)) for n in range(held)])
        with monkeypatch.context() as patched:
            counts = _Counts(patched, facade_io_counts)
            assert _run(root).held == held
            # A second pass retries the held blocks; same bound.
            assert _run(root).held == held
        reads[held] = counts.page_reads
        assert counts.child_builds == 0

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
    pages_listing = type(storage.dir_view(tmp_path).pages)
    real_list = pages_listing.list
    seen: list[bool] = []

    def counted(self: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(True)
        return real_list(self, *args, **kwargs)

    monkeypatch.setattr(pages_listing, "list", counted)
    listings = {}
    for questions in (1, 3):
        root = tmp_path / f"folds{questions}"
        wiki = _seed(root, pages=4)
        _pending(
            wiki,
            [_fold_block(n, f"missing-{n}+p1-person-1") for n in range(questions)],
        )
        before = len(seen)
        assert main(["ingest-answers", "--path", str(root)]) == 0
        listings[questions] = len(seen) - before

    assert listings[1] >= 1
    assert listings[3] == listings[1]


@pytest.mark.parametrize("change", ["deleted", "created"])
def test_fold_lookup_sees_pages_changed_after_the_listing(
    tmp_path: Path, change: str
) -> None:
    wiki = _seed(tmp_path, pages=2)
    view = storage.dir_view(wiki)
    lookup = _cmd_pending._FoldPageLookup()
    assert lookup.name_of(view, "p0-person-0") == "p0-person-0.md"

    if change == "deleted":
        (wiki / "p1-person-1.md").unlink()
        assert lookup.name_of(view, "p1-person-1") is None
    else:
        (wiki / "new-page.md").write_text(_page("n1", "New Page"), encoding="utf-8")
        assert lookup.name_of(view, "new-page") == "new-page.md"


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
