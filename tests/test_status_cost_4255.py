# SPDX-License-Identifier: Apache-2.0
"""A default ``status`` and ``doctor`` read no page (athenaeum#4255)."""

from __future__ import annotations

from pathlib import Path

import pytest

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
