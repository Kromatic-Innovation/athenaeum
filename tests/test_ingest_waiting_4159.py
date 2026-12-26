# SPDX-License-Identifier: Apache-2.0
"""Files no phase will compile are not waiting work (athenaeum#4159).

``ingest`` counts every ``*.md`` under the raw root; the compile phases claim
less. Each test builds one kind of unclaimed file on a temp store. ``run`` is
replaced by a fake, so no model is called.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

import athenaeum.librarian as librarian
from athenaeum.cli import main
from athenaeum.librarian import ingest
from tests.test_ingest_reindex import _seed_knowledge_root
from tests.test_raise_acceptance import _git_identity  # noqa: F401 - autouse fixture
from tests.test_store_intake_dispatch import Kb

_AUTO = "raw/auto-memory/scope/feedback_x.md"


def _store(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw" / "sessions").mkdir(parents=True)
    return root


def _put(root: Path, rel: str, text: str = "a note\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _fake_run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    auto_memory: bool | str = True,
    exit_code: int = 0,
    store_settled: tuple[str, ...] = (),
) -> list[int]:
    """Replace ``run``: it compiles nothing; *auto_memory* says the phase finished."""
    calls: list[int] = []

    def _run(*args: object, **kwargs: Any) -> int:
        calls.append(1)
        kwargs["out_run_stats"]["store_intake_settled"] = list(store_settled)
        if auto_memory:
            kwargs["out_run_stats"]["auto_memory_compiled"] = (
                {_AUTO: auto_memory} if isinstance(auto_memory, str) else {}
            )
        return exit_code

    monkeypatch.setattr(librarian, "run", _run)
    return calls


def _ingest(root: Path, tmp_path: Path, **kwargs: Any) -> Any:
    return ingest(
        raw_store=root / "raw",
        wiki_store=root / "wiki",
        store=root,
        cache_dir=tmp_path / "cache",
        **kwargs,
    )


@pytest.mark.parametrize(
    ("rel", "text", "reason"),
    [
        ("raw/loose.md", "a note\n", "no-source-directory"),
        ("raw/sessions/a/b/deep.md", "a note\n", "nested-too-deep"),
        ("raw/sessions/kept.md", "a note\n", "compiled-exempt"),
        (
            "raw/sessions/future.md",
            "---\nintake_format: 999\n---\nbody\n",
            "unsupported-format",
        ),
    ],
)
def test_a_file_no_phase_compiles_is_not_counted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    rel: str,
    text: str,
    reason: str,
) -> None:
    root = _store(tmp_path)
    _put(root, rel, text)
    if reason == "compiled-exempt":
        monkeypatch.setattr(librarian, "load_exempt", lambda _s: {"sessions/kept.md"})
        monkeypatch.setattr("athenaeum.intake.load_exempt", lambda _s: {"sessions/kept.md"})
    calls = _fake_run(monkeypatch)

    with caplog.at_level(logging.WARNING):
        first = _ingest(root, tmp_path)
    assert first.new_or_changed == 0
    assert first.summary()["set_aside"] == {reason: 1}
    assert f"reason={reason}" in caplog.text

    second = _ingest(root, tmp_path)
    assert second.noop and len(calls) == 1
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _ingest(root, tmp_path)
    assert "ingest-set-aside" not in caplog.text  # reported once


def test_auto_memory_is_stamped_once_its_phase_has_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)
    note = _put(root, _AUTO)
    digest = hashlib.sha256(note.read_bytes()).hexdigest()
    calls = _fake_run(monkeypatch, auto_memory=digest)

    first = _ingest(root, tmp_path)
    assert first.new_or_changed == 1 and first.waiting is None and first.set_aside is None
    assert _ingest(root, tmp_path).noop
    assert len(calls) == 1


@pytest.mark.parametrize(
    "rel",
    [
        "raw/auto-memory/scope/untyped.md",
        "raw/auto-memory/scope/20240410T120000Z-aaaaaaaa.md",
    ],
)
def test_a_file_auto_memory_does_not_claim_is_reported_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    rel: str,
) -> None:
    root = _store(tmp_path)
    _put(root, rel)
    calls = _fake_run(monkeypatch)

    with caplog.at_level(logging.WARNING):
        first = _ingest(root, tmp_path)
    assert first.set_aside == {"not-auto-memory": 1} and first.waiting is None
    assert "reason=not-auto-memory" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        second = _ingest(root, tmp_path)
    assert second.noop and len(calls) == 1
    assert second.set_aside == {"not-auto-memory": 1}
    assert "ingest-set-aside" not in caplog.text


def test_auto_memory_stays_waiting_until_its_phase_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)
    _put(root, _AUTO)
    _fake_run(monkeypatch, auto_memory=False)

    assert _ingest(root, tmp_path).summary()["waiting"] == {"auto-memory": 1}
    assert _ingest(root, tmp_path).new_or_changed == 1


def test_auto_memory_rewritten_by_the_phase_is_not_new_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)
    note = _put(root, _AUTO)
    rewritten = "---\nclaim_kind: fact\n---\na note\n"

    def _run(*args: object, **kwargs: Any) -> int:
        note.write_text(rewritten, encoding="utf-8")
        kwargs["out_run_stats"]["auto_memory_compiled"] = {
            _AUTO: hashlib.sha256(rewritten.encode()).hexdigest()
        }
        return 0

    monkeypatch.setattr(librarian, "run", _run)
    _ingest(root, tmp_path)
    assert _ingest(root, tmp_path).noop


def test_a_deadline_stop_still_stamps_what_auto_memory_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)
    _put(root, _AUTO)
    _fake_run(monkeypatch, exit_code=librarian.EXIT_GRACEFUL_PARTIAL)

    _ingest(root, tmp_path)
    assert _ingest(root, tmp_path).noop


def test_store_intake_is_stamped_after_its_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)
    _put(root, "raw/_stores/st_aaaaaaaaaaaa/inbox.md")
    calls = _fake_run(monkeypatch, store_settled=("raw/_stores/st_aaaaaaaaaaaa/inbox.md",))

    assert _ingest(root, tmp_path).new_or_changed == 1
    assert _ingest(root, tmp_path).noop and len(calls) == 1


def test_a_deferred_store_message_stays_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real dispatch defers a message for a store this install has not mounted."""
    from athenaeum.storage import facade_for
    from athenaeum.store_intake_dispatch import dispatch_store_intake

    root = _store(tmp_path)
    note = _put(root, "raw/_stores/st_aaaaaaaaaaaa/inbox.md", "not a message\n")
    report = dispatch_store_intake(facade_for(root), {}, cache_dir=tmp_path / "c")
    assert "st_aaaaaaaaaaaa/inbox.md" not in report.settled and report.deferred >= 1
    _fake_run(monkeypatch)
    _ingest(root, tmp_path)
    assert note.is_file()
    assert _ingest(root, tmp_path).summary()["waiting"] == {"store-intake": 1}


@pytest.mark.parametrize("rel", ["raw/_stores/stray.md", "raw/_stores/Not A Store/x.md"])
def test_a_file_store_dispatch_never_reads_is_set_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rel: str
) -> None:
    root = _store(tmp_path)
    _put(root, rel)
    _fake_run(monkeypatch)
    assert _ingest(root, tmp_path).set_aside == {"not-store-intake": 1}


@pytest.mark.parametrize("how", ["session", "targeted", "deadline"])
def test_a_reported_file_is_not_reported_again_after_other_ingests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    how: str,
) -> None:
    root = _store(tmp_path)
    _put(root, "raw/loose.md")
    _fake_run(monkeypatch)
    _ingest(root, tmp_path)
    target = _put(root, "raw/sessions/20240410T120000Z-aaaaaaaa.md")
    if how == "session":
        _ingest(root, tmp_path, session="some-session")
    elif how == "targeted":

        def _drain(*args: object, **_k: Any) -> int:
            target.unlink()
            return 0

        monkeypatch.setattr(librarian, "run", _drain)
        _ingest(root, tmp_path, raw_targets=[str(target)])
    else:
        _fake_run(monkeypatch, exit_code=librarian.EXIT_GRACEFUL_PARTIAL)
        _put(root, "raw/sessions/deep/er/x.md")
        _ingest(root, tmp_path)
    _fake_run(monkeypatch)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _ingest(root, tmp_path)
    assert "raw/loose.md" not in caplog.text
    assert "deep/er/x.md" not in caplog.text


def test_a_waiting_jsonl_record_is_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)
    calls = _fake_run(monkeypatch)
    _ingest(root, tmp_path)  # writes the stamp
    _put(root, "raw/sessions/20240410T120000Z-aaaaaaaa.jsonl", '{"k": 1}\n')

    result = _ingest(root, tmp_path)
    assert result.new_or_changed == 1 and not result.noop
    assert result.waiting == {"entity": 1}
    assert len(calls) == 2


def test_the_real_phases_report_what_they_handled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real ``run``, so the keys the phases export are checked against the
    stamp's own paths. The model client is a mock."""
    root = _seed_knowledge_root(tmp_path)
    kb = Kb(tmp_path / "env")
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(kb.config), encoding="utf-8")
    client = MagicMock()
    answer = client.messages.create.return_value
    answer.content = [SimpleNamespace(type="text", text="{}")]
    answer.usage = SimpleNamespace(
        input_tokens=1,
        output_tokens=1,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )
    answer.stop_reason = "end_turn"
    monkeypatch.setattr("anthropic.Anthropic", lambda **_k: client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
    claimed = _put(
        root,
        _AUTO,
        "---\nname: a rule\ntype: feedback\noriginSessionId: s1\n---\nDo it.\n",
    )
    _put(root, "raw/auto-memory/scope/untyped.md")
    deferred = _put(root, "raw/_stores/st_b6t3kd5wq2mx/inbox.md", "not a message\n")
    _put(root, "raw/loose.md")
    # A scope directory that is a symlink out of the knowledge root, which is
    # the ordinary layout for native memory.
    outside = tmp_path / "projects" / "linked"
    _put(outside, "feedback_y.md", "---\nname: y\ntype: feedback\n---\nBe brief.\n")
    (root / "raw" / "auto-memory" / "linked").symlink_to(outside)

    # Retire off, so the compiled note stays on disk as most of them do.
    first = _ingest(root, tmp_path, retire=False)

    assert first.exit_code == 0
    assert claimed.is_file() and deferred.is_file()
    assert first.set_aside == {"no-source-directory": 1, "not-auto-memory": 1}
    assert first.waiting == {"store-intake": 1}  # no mount: deferred, not handled
    second = _ingest(root, tmp_path, retire=False)
    assert second.new_or_changed == 1 and second.waiting == {"store-intake": 1}

    deferred.unlink()
    assert _ingest(root, tmp_path, retire=False).noop


def _hold(root: Path, ref: str, *, stuck: bool) -> None:
    """Record *ref* (``source/name``) in the stuck or never-ingest ledger."""
    from athenaeum import stuck_ledger
    from athenaeum.storage import facade_for

    class _Raw:
        content = (root / "raw" / ref).read_text(encoding="utf-8")

    entry = {"hash": stuck_ledger.stuck_content_hash(_Raw()), "failures": 99}
    wiki = facade_for(root)
    if stuck:
        stuck_ledger.write_stuck_ledger(wiki, {ref: entry})
    else:
        stuck_ledger.write_never_ingest_holdouts(wiki, {ref: entry})


@pytest.mark.parametrize(("stuck", "reason"), [(True, "stuck"), (False, "never-ingest")])
def test_a_held_raw_stops_counting_and_stops_the_backlog_trigger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stuck: bool,
    reason: str,
) -> None:
    root = _store(tmp_path)
    ref = "sessions/20240410T120000Z-aaaaaaaa.md"
    note = _put(root, f"raw/{ref}")
    _put(
        root,
        "athenaeum.yaml",
        "librarian:\n  reasoning_triggers:\n    backlog_files: 1\n    backlog_bytes: 1\n",
    )
    argv = ["ingest", "--evaluate-only", "--path", str(root), "--cache-dir", str(tmp_path / "c")]
    assert main(argv) == 2
    _hold(root, ref, stuck=stuck)
    capsys.readouterr()

    main(argv)
    out = capsys.readouterr().out
    assert '"backlog_files": 0' in out and '"backlog_bytes": 0' in out
    _fake_run(monkeypatch)
    result = _ingest(root, tmp_path)
    assert result.new_or_changed == 0 and result.set_aside == {reason: 1}

    note.write_text("edited\n", encoding="utf-8")  # an edit puts it back
    assert _ingest(root, tmp_path).new_or_changed == 1
