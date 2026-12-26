# SPDX-License-Identifier: Apache-2.0
"""A default ``status`` and ``doctor`` read no page (athenaeum#4255)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from athenaeum import librarian
from athenaeum import status as status_mod
from athenaeum.cli import main


@pytest.fixture
def kb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = tmp_path / "kb"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    for uid, typ in (("aaaa0001", "person"), ("bbbb0002", "company")):
        (root / "wiki" / f"{uid}-secretname.md").write_text(
            f"---\nuid: {uid}\nname: Page {uid}\ntype: {typ}\n---\n\nAn uncited claim here.\n",
            encoding="utf-8",
        )
    return root


def _status(kb: Path, capsys: pytest.CaptureFixture[str], *args: str) -> str:
    capsys.readouterr()
    assert main(["status", "--path", str(kb), *args]) == 0
    return capsys.readouterr().out


def _no_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    def walk(*args: object, **kwargs: object) -> None:
        raise AssertionError("a page was read")

    monkeypatch.setattr(status_mod, "_top_level_page_text", walk)


def test_an_unmeasured_figure_is_said_with_its_command(
    kb: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_pages(monkeypatch)
    out = _status(kb, capsys)
    for label in ("Wiki entities:", "over threshold):", "uncited-sentence ratio:"):
        (line,) = [ln for ln in out.splitlines() if label in ln]
        assert "not measured yet (run `athenaeum status --scan`)" in line


def test_a_measurement_is_shown_later_with_its_time(
    kb: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    measured = _status(kb, capsys, "--scan")
    assert "Wiki entities:        2" in measured and "as of" not in measured
    _no_pages(monkeypatch)
    out = _status(kb, capsys)
    assert "Page figures as of " in out and "status --scan` measures them again" in out
    for line in ("Wiki entities:        2", "  person: 1", "uncited-sentence ratio: 2"):
        assert line in out


def test_the_kept_figures_name_no_page(kb: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _status(kb, capsys, "--scan")
    (kept,) = (kb.parent / "cache").glob("status-corpus-*.json")
    assert "secretname" not in kept.read_text(encoding="utf-8")


def test_each_page_is_read_once(
    kb: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real = status_mod._top_level_page_text
    walks: list[int] = []

    def counted(*args: object, **kwargs: object) -> object:
        walks.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(status_mod, "_top_level_page_text", counted)
    _status(kb, capsys, "--scan")
    assert len(walks) == 1


def test_doctor_reads_every_page_only_with_scan(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def rows(*args: str) -> list[str]:
        capsys.readouterr()
        main(["doctor", "--path", str(kb), *args])
        out = capsys.readouterr().out
        return [ln for ln in out.splitlines() if "page_relations" in ln or "rejected" in ln]

    assert all("not measured yet; run `athenaeum doctor --scan`" in ln for ln in rows())
    assert all("as of" not in ln and "not measured" not in ln for ln in rows("--scan"))
    assert all("as of " in ln and ln.startswith("[OK]") for ln in rows())


def _lines(out: str, label: str) -> str:
    (line,) = [ln for ln in out.splitlines() if label in ln]
    return line


def _doctor(kb: Path, capsys: pytest.CaptureFixture[str], *args: str) -> str:
    capsys.readouterr()
    main(["doctor", "--path", str(kb), *args])
    return capsys.readouterr().out


def _kept_files(kb: Path) -> list[Path]:
    return sorted((kb.parent / "cache").glob("status-corpus-*.json"))


@pytest.mark.parametrize("how", ["missing", "empty", "mode-000", "mode-400"])
def test_a_wiki_that_shows_no_page_measures_nothing(
    kb: Path, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    wiki = kb / "wiki"
    aside = kb / "aside"
    if how in ("missing", "empty"):
        wiki.rename(aside)
        if how == "empty":
            wiki.mkdir()
    else:
        wiki.chmod(0 if how == "mode-000" else 0o400)
    try:
        out = _status(kb, capsys, "--scan")
        checks = _doctor(kb, capsys, "--scan")
    finally:
        if how.startswith("mode"):
            wiki.chmod(0o755)
    for label in ("Wiki entities:", "uncited-sentence ratio:"):
        assert "could not be measured" in _lines(out, label)
    for label in ("page_relations", "merge_rejected_with_targets:"):
        line = _lines(checks, label)
        assert "could not be measured" in line and "[OK]" not in line
    assert "2 check(s) not measured" in checks and "All checks passed" not in checks
    assert _kept_files(kb) == []


def test_the_last_line_counts_the_unmeasured_checks(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _doctor(kb, capsys)
    assert "2 check(s) not measured" in out and "All checks passed" not in out
    assert "not measured" not in _doctor(kb, capsys, "--scan")


def test_a_kept_failure_stays_a_failure_and_says_how_to_confirm(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = kb / "wiki" / "aaaa0001-secretname.md"
    page.write_text(
        "---\nuid: aaaa0001\nname: A\ntype: person\nmerge_rejected_with: [secretname-gone]\n"
        "---\n\nx\n",
        encoding="utf-8",
    )
    _doctor(kb, capsys, "--scan")
    page.unlink()
    out = _doctor(kb, capsys)
    line = _lines(out, "] merge_rejected_with_targets:")
    assert line.startswith("[FAIL]") and "under an hour ago" in line
    assert "doctor --scan` to confirm a repair" in out
    assert all("secretname" not in f.read_text(encoding="utf-8") for f in _kept_files(kb))


@pytest.mark.parametrize(
    "front",
    [
        "- a\n- b",
        "uid: cccc0003\nname: C\ntype: [person, company]",
        "uid: cccc0003\nname: C\nwhen: 2020-13-45",
    ],
    ids=["list", "type-is-a-list", "impossible-date"],
)
def test_a_malformed_page_is_skipped_or_counted_never_fatal(
    kb: Path, capsys: pytest.CaptureFixture[str], front: str
) -> None:
    (kb / "wiki" / "cccc0003-odd.md").write_text(f"---\n{front}\n---\n\nx\n", encoding="utf-8")
    out = _status(kb, capsys, "--scan")
    assert _lines(out, "Wiki entities:").split()[-1] in ("2", "3")
    _doctor(kb, capsys, "--scan")


def test_a_type_taken_from_a_page_is_not_written_down(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (kb / "wiki" / "cccc0003-odd.md").write_text(
        "---\nuid: cccc0003\nname: C\ntype: secretname-type\n---\n\nx\n", encoding="utf-8"
    )
    _status(kb, capsys, "--scan")
    (kept,) = _kept_files(kb)
    assert "secretname" not in kept.read_text(encoding="utf-8")
    assert "  other: 1" in _status(kb, capsys)


def test_each_root_keeps_its_own_figures(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = kb.parent / "other"
    (other / "wiki").mkdir(parents=True)
    (other / "wiki" / "p.md").write_text("---\nname: P\ntype: person\n---\nx\n")
    _status(kb, capsys, "--scan")
    _status(other, capsys, "--scan")
    assert "Wiki entities:        2" in _status(kb, capsys)
    assert "Wiki entities:        1" in _status(other, capsys)


def test_nothing_is_kept_when_a_page_could_not_be_read(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = kb / "wiki" / "aaaa0001-secretname.md"
    page.chmod(0)
    try:
        _status(kb, capsys, "--scan")
    finally:
        page.chmod(0o644)
    assert _kept_files(kb) == []


@pytest.mark.parametrize("damaged", ["[" * 100_000, "not json", "[]"], ids=["deep", "text", "list"])
def test_a_damaged_file_reads_as_unmeasured(
    kb: Path, capsys: pytest.CaptureFixture[str], damaged: str
) -> None:
    _status(kb, capsys, "--scan")
    (kept,) = _kept_files(kb)
    kept.write_text(damaged, encoding="utf-8")
    assert "not measured yet" in _lines(_status(kb, capsys), "Wiki entities:")


@pytest.mark.parametrize("at", ["", "2999-01-01T00:00:00Z", "soon"])
def test_a_time_that_cannot_be_right_is_unknown(
    kb: Path, capsys: pytest.CaptureFixture[str], at: str
) -> None:
    _status(kb, capsys, "--scan")
    (kept,) = _kept_files(kb)
    value = json.loads(kept.read_text(encoding="utf-8"))
    kept.write_text(json.dumps({**value, "measured_at": at}), encoding="utf-8")
    assert "time unknown" in _lines(_status(kb, capsys), "Page figures as of")


def _run(kb: Path, *args: str) -> int:
    return main(["run", "--knowledge-root", str(kb), *args])


@pytest.fixture
def compiled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(librarian, "run", lambda *a, **k: 0)


def test_run_keeps_both_reports_fresh(
    kb: Path, capsys: pytest.CaptureFixture[str], compiled: None
) -> None:
    assert _run(kb) == 0
    assert "Wiki entities:        2" in _status(kb, capsys)
    assert "not measured" not in _doctor(kb, capsys)


def test_a_failing_refresh_does_not_fail_the_run(
    kb: Path, monkeypatch: pytest.MonkeyPatch, compiled: None
) -> None:
    def broken(*args: object) -> None:
        raise RuntimeError("injected")

    monkeypatch.setattr(status_mod, "refresh_corpus_figures", broken)
    assert _run(kb) == 0


@pytest.mark.parametrize(
    ("args", "rc"), [([], 75), (["--max-runtime", "1"], 0)], ids=["deadline-hit", "no-time-left"]
)
def test_run_measures_nothing_past_its_deadline(
    kb: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], rc: int
) -> None:
    monkeypatch.setattr(librarian, "run", lambda *a, **k: rc)
    assert _run(kb, *args) == rc
    assert _kept_files(kb) == []


def test_ingest_measures_only_when_the_figures_are_a_day_old(
    kb: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    done = SimpleNamespace(
        exit_code=0,
        file_outcomes=None,
        poll_only=False,
        did_work=False,
        takeable=False,
        summary=lambda: {"command": "ingest"},
    )
    monkeypatch.setattr(librarian, "ingest", lambda *a, **k: done)
    walks: list[int] = []
    real = status_mod.refresh_corpus_figures

    def counted(*args: object) -> None:
        walks.append(1)
        real(*args)

    monkeypatch.setattr(status_mod, "refresh_corpus_figures", counted)
    for _ in range(2):
        assert main(["ingest", "--path", str(kb)]) == 0
    assert len(walks) == 1
    for kept in _kept_files(kb):
        value = json.loads(kept.read_text(encoding="utf-8"))
        kept.write_text(json.dumps({**value, "measured_at": "2020-01-01T00:00:00Z"}))
    assert main(["ingest", "--path", str(kb)]) == 0
    assert len(walks) == 2
