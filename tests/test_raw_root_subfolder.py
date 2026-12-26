# SPDX-License-Identifier: Apache-2.0
"""A folder inside ``raw/`` limits a run or a drain to the files under it (athenaeum#3919).

The raw intake stays ``<knowledge-root>/raw``, so a file keeps the ref, manifest key
and stuck-ledger key a run over all of the intake gives it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import drain, librarian, storage
from athenaeum.cli import main
from athenaeum.compiled_exempt import mark_exempt
from athenaeum.corrections import find_correction_batches
from athenaeum.intake import check_raw_retention, discover_raw_files
from athenaeum.intake_audit import find_unclaimed_raw_files
from athenaeum.librarian import run
from athenaeum.storage import content_reader_for, facade_for
from tests.test_librarian_deadline import _seed_knowledge_root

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
    keys = set(librarian._load_stuck_ledger(held))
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
