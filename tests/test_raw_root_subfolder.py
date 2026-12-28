# SPDX-License-Identifier: Apache-2.0
"""A folder inside ``raw/`` limits a run or a drain to the files under it (athenaeum#3919).

The raw intake stays ``<knowledge-root>/raw``, so a file keeps the ref, manifest key
and stuck-ledger key a run over all of the intake gives it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import drain, librarian, run_bookkeeping, storage
from athenaeum.cli import main
from athenaeum.compiled_exempt import mark_exempt
from athenaeum.corrections import find_correction_batches
from athenaeum.intake import (
    check_raw_retention,
    discover_raw_files,
    discover_shape_rule_extra_intake_files,
)
from athenaeum.intake_audit import find_unclaimed_raw_files
from athenaeum.librarian import run
from athenaeum.storage import content_reader_for, facade_for
from tests.test_librarian_deadline import (
    _seed_knowledge_root,
    _writing_process_one_factory,
)

_IN_FOLDER = "notes/20261201T000000Z-bbbb2222.md"
_DEEPER = "notes/deep/20261201T000000Z-cccc3333.md"
_OUTSIDE = "other/20261201T000000Z-dddd4444.md"


def _knowledge_root(tmp_path: Path) -> Path:
    tmp_path.mkdir(exist_ok=True)
    root = _seed_knowledge_root(tmp_path, n_files=0)
    for ref in (_IN_FOLDER, _DEEPER, _OUTSIDE):
        path = root / "raw" / ref
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"Met with Alice Zhang about {path.stem}.\n", encoding="utf-8")
    return root


@pytest.fixture(autouse=True)
def _no_provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    monkeypatch.delenv("ATHENAEUM_MAX_API_CALLS", raising=False)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))


def _compiled_refs(
    monkeypatch: pytest.MonkeyPatch, root: Path, raw_folder: str | None = None
) -> tuple[set[str], set[str]]:
    """The refs a run over *raw_folder* hands the compile, and the stuck-ledger keys."""
    seen: set[str] = set()

    def fail(raw, *args, **kwargs):
        seen.add(raw.ref)
        raise ValueError("boom")

    monkeypatch.setattr("athenaeum.librarian.process_one", fail)
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_THRESHOLD", "1")
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")
    stats: dict = {}
    # The store is held open, as the command holds it.
    held = storage.facade_for(root)
    run(
        held,
        raw_folder=raw_folder,
        max_api_calls=100,
        max_runtime=0,
        out_run_stats=stats,
    )
    keys = set(run_bookkeeping.load_stuck_ledger(held))
    assert keys == {entry["ref"] for entry in stats["stuck_files"]}
    return seen, keys


@pytest.mark.parametrize("extra", [["--cluster-only"], ["--dry-run"], []])
def test_run_command_accepts_a_raw_sub_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    monkeypatch.setattr(
        "athenaeum.librarian.process_one",
        lambda *a, **k: (_ for _ in ()).throw(ValueError("boom")),
    )

    def command(name: str, *folder: str) -> int:
        root = _knowledge_root(tmp_path / name)
        raw_root = root.joinpath("raw", *folder)
        args = ["run", "--knowledge-root", str(root), "--raw-root", str(raw_root)]
        return main([*args, *extra])

    # A run whose files fail to compile exits non-zero; over a folder inside raw/ it
    # ends as it does over all of raw/.
    assert command("part", "notes") == command("whole")


def test_sub_folder_run_keeps_the_refs_and_ledger_keys_of_a_whole_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole_root = _knowledge_root(tmp_path / "whole")
    part_root = _knowledge_root(tmp_path / "part")
    whole_refs, whole_keys = _compiled_refs(monkeypatch, whole_root)
    part_refs, part_keys = _compiled_refs(monkeypatch, part_root, "notes")

    assert part_refs == {ref for ref in whole_refs if ref.startswith("notes/")}
    assert part_keys == {key for key in whole_keys if key.startswith("notes/")}
    assert part_refs and part_keys
    assert whole_refs - part_refs


def test_a_link_inside_raw_limits_the_run_to_the_folder_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _knowledge_root(tmp_path)
    (root / "raw" / "alias").symlink_to(root / "raw" / "other", target_is_directory=True)
    refs: set[str] = set()

    def fail(raw, *args, **kwargs):
        refs.add(raw.ref)
        raise ValueError("boom")

    monkeypatch.setattr("athenaeum.librarian.process_one", fail)
    alias = root / "raw" / "alias"
    main(["run", "--knowledge-root", str(root), "--raw-root", str(alias)])
    assert {ref.split("/")[0] for ref in refs} == {"other"}


@pytest.mark.parametrize("folder", ["..", "../wiki", "."])
def test_run_refuses_a_raw_folder_outside_raw(tmp_path: Path, folder: str) -> None:
    root = _knowledge_root(tmp_path)
    with pytest.raises(ValueError, match="not a folder inside raw/"):
        run(
            facade_for(root),
            raw_folder=folder,
            dry_run=True,
        )


def test_every_walk_of_raw_takes_the_folder(tmp_path: Path) -> None:
    root = _knowledge_root(tmp_path)
    envelope = (
        '{"record": "batch", "schema_version": 1, "batch_id": "b1", "created_at": "2026-12-01"}\n'
    )
    for source in ("notes", "other"):
        (root / "raw" / source / "batch.jsonl").write_text(envelope, encoding="utf-8")
        (root / "raw" / source / "loose.bin").write_bytes(b"x" * 64)
    store = storage.facade_for(root)
    reader = content_reader_for(root, {})

    found = discover_raw_files(store, {}, reader=reader, raw_folder="notes/deep")
    assert [raw.path for raw in found] == [root / "raw" / _DEEPER]

    batches = find_correction_batches(store, raw_folder="notes")
    assert [source for _path, source, _envelope in batches] == ["notes"]
    assert len(find_correction_batches(store)) == 2

    unclaimed = find_unclaimed_raw_files(store, store, {}, raw_folder="notes")
    assert unclaimed
    assert all((root / "raw" / "notes") in item.path.parents for item in unclaimed)

    config = {"librarian": {"raw_retention": {"max_file_bytes": 1}}}
    report = check_raw_retention(store, config, raw_folder="notes")
    assert report["oversize_files"]
    assert all(item["path"].startswith("notes/") for item in report["oversize_files"])


def test_drain_command_counts_and_drains_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _knowledge_root(tmp_path)
    captured: dict = {}

    def fake_drain(**kwargs) -> int:
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(drain, "run_drain", fake_drain)
    code = main(
        [
            "drain",
            "--knowledge-root",
            str(root),
            "--raw-root",
            str(root / "raw" / "notes" / "deep"),
            "--max-usd",
            "1",
            "--yes",
        ]
    )
    assert code == 0
    assert "raw backlog:      1 file(s)" in capsys.readouterr().out
    assert captured["raw_folder"] == "notes/deep"
    assert captured.get("raw_location") is None


def test_drain_backlog_counts_only_the_folder(tmp_path: Path) -> None:
    root = _knowledge_root(tmp_path)
    store = storage.facade_for(root)
    windows: list[dict] = []

    def one_window(*args: object, **kwargs) -> int:
        windows.append(kwargs)
        for ref in (_IN_FOLDER, _DEEPER):
            (root / "raw" / ref).unlink()
        return 0

    code = drain.run_drain(
        store=store,
        raw_folder="notes",
        max_usd=1.0,
        max_files=None,
        config={},
        run_fn=one_window,
        ledger_path=tmp_path / "ledger.jsonl",
    )
    # The file left in other/ is not backlog: the drain ends after one window.
    assert code == 0
    assert [window["raw_folder"] for window in windows] == ["notes"]


def test_a_ref_in_the_exempt_manifest_is_skipped_by_both_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, folder in (("whole", ()), ("part", ("notes",))):
        root = _knowledge_root(tmp_path / name)
        mark_exempt(storage.facade_for(root), [_IN_FOLDER])
        refs, _keys = _compiled_refs(monkeypatch, root, *folder)
        # A file of a source's subfolder has the ref "<source>/<name>".
        assert "notes/20261201T000000Z-cccc3333.md" in refs
        assert _IN_FOLDER not in refs


def test_every_phase_of_a_run_is_handed_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    walks = (
        "discover_raw_files",
        "discover_unclaimed_shape_rule_candidates",
        "run_shape_rule_phase",
        "run_intake_audit",
        "check_raw_retention",
        "run_correction_phase",
    )
    handed: dict[str, set[str | None]] = {name: set() for name in walks}

    def spy(name: str):
        walk = getattr(librarian, name)

        def call(*args, **kwargs):
            handed[name].add(kwargs.get("raw_folder"))
            return walk(*args, **kwargs)

        return call

    for name in walks:
        monkeypatch.setattr(librarian, name, spy(name))
    root = _knowledge_root(tmp_path)
    _compiled_refs(monkeypatch, root, "notes")
    assert handed == {name: {"notes"} for name in walks}


_LIST = "# Deferred work\n\n## Deferred raw files\n\n- other/20261201T000000Z-dddd4444.md\n"


@pytest.mark.parametrize("kind", ["clean", "empty", "cluster-only", "merge-only", "budget"])
def test_sub_folder_run_leaves_the_deferred_work_list_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    root = _knowledge_root(tmp_path)
    manifest = root / "wiki" / librarian.DEFERRED_MANIFEST_NAME
    manifest.write_text(_LIST, encoding="utf-8")
    (root / "raw" / "empty").mkdir()
    monkeypatch.setattr(
        "athenaeum.librarian.process_one",
        _writing_process_one_factory(root / "wiki"),
    )
    kwargs: dict = {
        "clean": {},
        "empty": {},
        "cluster-only": {"cluster_only": True},
        "merge-only": {"merge_only": True},
        "budget": {"max_api_calls": 0},
    }[kind]
    held = storage.facade_for(root)
    code = run(
        held,
        raw_folder="empty" if kind == "empty" else "notes",
        max_runtime=0,
        **kwargs,
    )
    # A run that stops on its budget does not exit 0.
    assert held and (kind == "budget" or code == 0)
    assert manifest.read_text(encoding="utf-8") == _LIST


def test_a_clean_whole_run_still_removes_the_deferred_work_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _knowledge_root(tmp_path)
    manifest = root / "wiki" / librarian.DEFERRED_MANIFEST_NAME
    manifest.write_text(_LIST, encoding="utf-8")
    monkeypatch.setattr(
        "athenaeum.librarian.process_one",
        _writing_process_one_factory(root / "wiki"),
    )
    held = storage.facade_for(root)
    assert run(held, max_runtime=0) == 0
    assert not manifest.exists()


@pytest.mark.parametrize("command", [["run"], ["run", "--dry-run"], ["drain"]])
@pytest.mark.parametrize("target", ["nots", "notes/20261201T000000Z-bbbb2222.md"])
def test_a_raw_root_that_is_not_a_folder_is_refused_before_any_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
    target: str,
) -> None:
    root = _knowledge_root(tmp_path)

    def never(*args, **kwargs):
        raise AssertionError("work started")

    monkeypatch.setattr("athenaeum.librarian.run", never)
    monkeypatch.setattr("athenaeum._cmd_run.run", never, raising=False)
    monkeypatch.setattr(drain, "run_drain", never)
    extra = ["--max-usd", "1", "--yes"] if command == ["drain"] else []
    args = [*command, "--knowledge-root", str(root), "--raw-root", str(root / "raw" / target)]
    assert main([*args, *extra]) == 1
    err = capsys.readouterr().err
    assert err.count("error:") == 1
    assert "not an existing, readable folder" in err


@pytest.mark.parametrize("folder", ["answers", "_stores", "notes/deep/deeper", "empty"])
def test_a_folder_a_run_reads_nothing_in_says_so_and_exits_zero(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, folder: str
) -> None:
    root = _knowledge_root(tmp_path)
    (root / "raw" / folder).mkdir(parents=True, exist_ok=True)
    args = ["run", "--knowledge-root", str(root), "--raw-root", str(root / "raw" / folder)]
    with caplog.at_level("INFO"):
        assert main(args) == 0
    said = [r for r in caplog.records if f"under raw/{folder}" in r.getMessage()]
    assert [r.levelname for r in said] == ["INFO"]


def test_drain_names_the_folder_it_found_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _knowledge_root(tmp_path)
    (root / "raw" / "empty").mkdir()
    args = ["drain", "--knowledge-root", str(root), "--raw-root", str(root / "raw" / "empty")]
    assert main([*args, "--max-usd", "1", "--yes"]) == 0
    assert "under raw/empty is empty" in capsys.readouterr().out


def test_extra_intake_roots_take_the_folder(tmp_path: Path) -> None:
    root = _knowledge_root(tmp_path)
    for scope in ("scope-a", "scope-b"):
        path = root / "raw" / "auto-memory" / scope / "note.md"
        path.parent.mkdir(parents=True)
        path.write_text("A note.\n", encoding="utf-8")
    config = {"recall": {"extra_intake_roots": ["raw/auto-memory"]}}
    store = storage.facade_for(root)
    reader = content_reader_for(root, config)

    def scopes(folder: str | None) -> list[str]:
        found = discover_shape_rule_extra_intake_files(
            store, config, reader=reader, raw_folder=folder
        )
        return sorted(raw.path.parent.name for raw in found)

    assert scopes(None) == ["scope-a", "scope-b"]
    assert scopes("auto-memory/scope-a") == ["scope-a"]


def test_the_audit_claims_the_batches_of_the_folder_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _knowledge_root(tmp_path)
    envelope = (
        '{"record": "batch", "schema_version": 1, "batch_id": "b1", "created_at": "2026-12-01"}\n'
    )
    (root / "raw" / "notes" / "batch.jsonl").write_text(envelope, encoding="utf-8")
    handed: list[str | None] = []

    def spy(*args, **kwargs):
        handed.append(kwargs.get("raw_folder"))
        return find_correction_batches(*args, **kwargs)

    monkeypatch.setattr("athenaeum.intake_audit.find_correction_batches", spy)
    store = storage.facade_for(root)
    unclaimed = find_unclaimed_raw_files(store, store, {}, raw_folder="notes")
    # Dropping the folder here changes no result, only which files are opened.
    assert handed == ["notes"]
    assert root / "raw" / "notes" / "batch.jsonl" not in [item.path for item in unclaimed]


def test_one_run_takes_the_batches_and_rule_files_of_the_folder_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _knowledge_root(tmp_path)
    (root / "athenaeum.yaml").write_text(
        "librarian:\n  hold_unscreened_raw: false\n", encoding="utf-8"
    )
    rules = root / "rules"
    rules.mkdir()
    (rules / "drop.yaml").write_text(
        "version: 1\nname: drop\nmode: live\ndisposition: drop\n"
        "match:\n  format: jsonl\n  filename_glob: 'rec-*'\n",
        encoding="utf-8",
    )
    envelope = (
        '{"record": "batch", "schema_version": 1, "submitter": "%s", '
        '"batch_id": "20260806T030000Z-1a2b3c4d", "created_at": "2026-08-06T03:00:00Z"}\n'
    )
    written: dict[str, list[Path]] = {}
    for source in ("inside-monitor", "outside-monitor"):
        folder = root / "raw" / source
        folder.mkdir()
        batch = folder / "20260806T140211Z-9f3ac1d2.jsonl"
        batch.write_text(envelope % source, encoding="utf-8")
        record = folder / "rec-20260806T140211Z-9f3ac1d2.jsonl"
        record.write_text('{"status": "bounced"}\n', encoding="utf-8")
        written[source] = [batch, record]
    before = [path.read_bytes() for path in written["outside-monitor"]]
    monkeypatch.setattr(
        "athenaeum.librarian.process_one",
        _writing_process_one_factory(root / "wiki"),
    )
    held = storage.facade_for(root)
    code = run(held, raw_folder="inside-monitor", max_runtime=0)
    assert held and code == 0
    assert [path.exists() for path in written["inside-monitor"]] == [False, False]
    assert [path.read_bytes() for path in written["outside-monitor"]] == before
    rows = root / "wiki" / "_shape_rule_dispositions.jsonl"
    said = rows.read_text(encoding="utf-8")
    assert "inside-monitor" in said and "outside-monitor" not in said


@pytest.mark.parametrize("folder", [None, "notes"])
def test_the_owner_bridge_is_skipped_for_a_sub_folder_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str | None
) -> None:
    root = _knowledge_root(tmp_path)
    assert main(["owner", "set", "--name", "Riley Quill", "--path", str(root)]) == 0
    scope = root / "raw" / "auto-memory" / "_unscoped"
    scope.mkdir(parents=True)
    (scope / "user_coffee.md").write_text(
        "---\nname: coffee\ndescription: a note\nmetadata:\n  type: user\n"
        "claim_kind: fact\nbucket: durable\n---\nI prefer oat milk.\n",
        encoding="utf-8",
    )
    calls: list[int] = []

    def bridge(*args, **kwargs) -> int:
        calls.append(1)
        return 0

    monkeypatch.setattr("athenaeum.memory_passes.bridge_owner_memories", bridge)
    monkeypatch.setattr(
        "athenaeum.librarian.process_one",
        _writing_process_one_factory(root / "wiki"),
    )
    held = storage.facade_for(root)
    run(held, raw_folder=folder, max_runtime=0)
    assert held
    assert calls == ([] if folder else [1])


def test_run_takes_an_open_store_and_keyword_arguments(tmp_path: Path) -> None:
    root = _knowledge_root(tmp_path)
    with pytest.raises(TypeError, match="open StorageFacade"):
        run(root, dry_run=True)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="positional"):
        run(facade_for(root), True)  # type: ignore[misc]


def test_run_refuses_a_surface_as_the_raw_location(tmp_path: Path) -> None:
    root = _knowledge_root(tmp_path)
    (root / "team").mkdir()
    (root / "athenaeum.yaml").write_text(
        "storage:\n  history: none\n  adapters:\n"
        "    team: {backing_store: markdown, surface_root: team}\n",
        encoding="utf-8",
    )
    with pytest.raises(TypeError):
        run(facade_for(root), raw_location="team", dry_run=True)


@pytest.mark.parametrize("command", ["run", "drain"])
def test_a_raw_root_that_cannot_be_walked_never_means_all_of_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    root = _knowledge_root(tmp_path)
    seen: list[str] = []
    monkeypatch.setattr(
        "athenaeum.librarian.process_one", lambda raw, *a, **k: seen.append(raw.ref)
    )
    monkeypatch.setattr(drain, "run_drain", lambda **_kw: seen.append("drain") or 0)
    odd = root / "raw" / "missing" / ".." / "notes"
    extra = ["--max-usd", "1", "--yes"] if command == "drain" else []
    main([command, "--knowledge-root", str(root), "--raw-root", str(odd), *extra])
    assert seen == []


@pytest.mark.parametrize("command", ["run", "drain"])
def test_a_raw_root_that_is_another_raw_location_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """Only the default raw/ means all of the intake (athenaeum#3919).

    If ``storage.location_of`` ever names a location other than the default for the
    ``--raw-root`` folder, the command exits 1 before any work rather than running
    over the store's default raw/ in that location's place.
    """
    root = _knowledge_root(tmp_path)
    real_location_of = storage.location_of

    def location_of(store, folder, namespace):
        if namespace == "raw" and Path(folder) == root / "raw":
            return "team-raw"
        return real_location_of(store, folder, namespace)

    monkeypatch.setattr("athenaeum.storage.location_of", location_of)
    seen: list[str] = []
    monkeypatch.setattr("athenaeum.librarian.run", lambda *a, **k: seen.append("run") or 0)
    monkeypatch.setattr(drain, "run_drain", lambda **_kw: seen.append("drain") or 0)
    extra = ["--max-usd", "1", "--yes"] if command == "drain" else ["--dry-run"]
    args = [command, "--knowledge-root", str(root), "--raw-root", str(root / "raw")]
    assert main([*args, *extra]) == 1
    assert seen == []
