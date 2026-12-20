# SPDX-License-Identifier: Apache-2.0
"""The small CLI writers run under an open store (athenaeum#3849, parent athenaeum#3646).

Each test drives one entry point through ``athenaeum.cli.main`` on a fresh
knowledge root, with no store opened by the test itself, and asserts that none of
the write sites of that command took the unbound branch of ``DirView._access``
(a write no open store owns goes straight to disk, ungated).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.cli import main
from athenaeum.drops import DROP_STAGE_CLASSIFY, record_drop
from athenaeum.models import parse_frontmatter
from athenaeum.storage import as_store
from tests.test_authority_manifest import _VALID_MANIFEST_YAML
from tests.test_note_corrections import (
    _SOURCE_BODY,
    BID_1,
    _write_batch,
)
from tests.test_note_corrections import (
    SOURCE_UID as NOTES_SOURCE_UID,
)
from tests.test_note_corrections import (
    _write_page as _write_note_page,
)
from tests.test_page_decompose import (
    DESCRIPTION,
    FIXTURE_DIR,
    SUBJECT_UNTIL,
)
from tests.test_page_decompose import SOURCE_UID as DECOMPOSE_SOURCE_UID
from tests.test_pii_restore_tool import _build_fixture_repo
from tests.unbound_writes import record_unbound_writes


def _forget_open_stores() -> None:
    """Drop the process-wide record of stores opened so far (as ``tests/conftest.py`` does)."""
    from athenaeum.storage import facade

    with facade._RETAINED_LOCK:
        facade._OPEN_FACADES.clear()
        facade._RETAINED.clear()


def _page(wiki: Path, uid: str, name: str) -> Path:
    wiki.mkdir(parents=True, exist_ok=True)
    path = wiki / f"{uid}-{name.lower().replace(' ', '-')}.md"
    path.write_text(
        f"---\nuid: {uid}\ntype: reference\nname: {name}\n---\n\nBody.\n", encoding="utf-8"
    )
    return path


def test_authority_convert_apply_is_bound(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    (root / "authority-manifest.yaml").write_text(_VALID_MANIFEST_YAML, encoding="utf-8")
    page = _page(root / "wiki", "dup00001", "Dup")
    with record_unbound_writes() as writes:
        rc = main(
            [
                "authority", "convert", "--path", str(root), "--page", str(page),
                "--source-slug", "skill-dijkstra", "--apply",
            ]
        )  # fmt: skip
    assert rc == 0
    meta, _ = parse_frontmatter(page.read_text(encoding="utf-8"))
    assert meta.get("pointer_stub") is True
    assert not writes.from_modules("_cmd_authority.py"), writes.describe()


def test_axiom_promote_and_demote_are_bound(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    with record_unbound_writes() as writes:
        for verb in ("promote", "demote"):
            rc = main(
                [
                    "axiom", verb, "--path", str(root), "--slug", "abc123",
                    "--reason", "because", "--by", "tester",
                ]
            )  # fmt: skip
            assert rc == 0
    ledgers = [p for p in root.rglob("*") if p.is_file() and "axiom" in p.name]
    assert ledgers and sum(len(p.read_text().splitlines()) for p in ledgers) == 2
    assert not writes.from_modules("axiom_governance.py"), writes.describe()


def test_calibration_review_and_close_not_applicable_are_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.calibration import read_calibration_ledger
    from tests.test_calibration_cli import _seed_audit, _seed_default_acceptance_audit

    monkeypatch.setenv("ATHENAEUM_REASONING_TIER_AUDITING_ENABLED", "1")
    root = tmp_path / "knowledge"
    root.mkdir()
    from athenaeum import storage

    seeded = storage.facade_for(root)
    audit_id = _seed_audit(seeded, tier="T2", verdict="approve", pid="p2")
    da_id = _seed_default_acceptance_audit(seeded, "merge-1")
    with record_unbound_writes() as writes:
        assert main(
            ["calibration", "review", "--path", str(root), "--id", audit_id, "--verdict", "reject"]
        ) == 0
        reviewed = len(read_calibration_ledger(as_store(root)))
        assert main(["calibration", "close-not-applicable", "--path", str(root), "--apply"]) == 0
    assert da_id in {r["id"] for r in read_calibration_ledger(as_store(root))}
    assert reviewed >= 2  # the sampled record plus the review record
    assert not writes.from_modules("calibration.py"), writes.describe()


def test_drops_restore_is_bound(tmp_path: Path) -> None:
    from athenaeum.storage import facade_for

    root = tmp_path / "knowledge"
    root.mkdir()
    store = facade_for(root)
    record_drop(
        store, raw_ref="sessions/a.md", content="kept text", stage=DROP_STAGE_CLASSIFY,
        reason=None, run_id="run-1",
    )  # fmt: skip
    _forget_open_stores()  # no store of the test's own is left open
    with record_unbound_writes() as writes:
        rc = main(["drops", "restore", "sessions/a.md", "--path", str(root)])
    assert rc == 0
    restored = list((root / "raw" / "sessions").glob("*.md"))
    assert restored and "kept text" in restored[0].read_text(encoding="utf-8")
    assert not writes.from_modules("drops.py"), writes.describe()


def test_correct_notes_apply_is_bound(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    _write_note_page(
        wiki / f"{NOTES_SOURCE_UID}-jamie.md", uid=NOTES_SOURCE_UID, name="Jamie",
        body=_SOURCE_BODY,
    )  # fmt: skip
    batch = _write_batch(root, "b-open-store", [{"bullet_id": BID_1, "action": "drop"}])
    with record_unbound_writes() as writes:
        rc = main(
            ["correct-notes", NOTES_SOURCE_UID, "--batch", str(batch), "--path", str(root)]
        )
    assert rc == 0
    text = (wiki / f"{NOTES_SOURCE_UID}-jamie.md").read_text(encoding="utf-8")
    assert "Jamie switched teams" not in text
    assert not writes.from_modules("note_corrections.py"), writes.describe()


def test_owner_set_is_bound(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    with record_unbound_writes() as writes:
        rc = main(["owner", "set", "--path", str(root), "--name", "Ada Example"])
    assert rc == 0
    assert list((root / "wiki").glob("*.md"))
    assert "uid" in (root / "athenaeum.yaml").read_text(encoding="utf-8")
    assert not writes.from_modules("owner_page.py"), writes.describe()


def test_relate_is_bound(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    parent = _page(root / "wiki", "parent01", "Acme Corp")
    _page(root / "wiki", "child001", "Client Counts")
    with record_unbound_writes() as writes:
        rc = main(["relate", "--child", "child001", "--parent", "parent01", "--path", str(root)])
    assert rc == 0
    assert "child001" in parent.read_text(encoding="utf-8")
    assert not writes.from_modules("page_relations.py"), writes.describe()


def test_decompose_page_apply_is_bound(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    for page in sorted((FIXTURE_DIR / "wiki").glob("*.md")):
        (root / "wiki" / page.name).write_bytes(page.read_bytes())
    op = tmp_path / "operator"  # operator-named files live outside the store
    op.mkdir()
    for name in ("rewrite_body.md", "resolutions.json"):
        (op / name).write_bytes((FIXTURE_DIR / name).read_bytes())
    argv = [
        "decompose-page", DECOMPOSE_SOURCE_UID, "--path", str(root),
        "--subject-until", SUBJECT_UNTIL, "--report", str(op / "report.json"),
    ]  # fmt: skip
    assert main(argv) == 0  # dry run writes the report the apply reads
    _forget_open_stores()  # the dry run reads through a store of its own; apply starts bare
    source = root / "wiki" / "src00001-fixture-pipeline-tool.md"
    before = source.read_text(encoding="utf-8")
    with record_unbound_writes() as writes:
        rc = main(
            [
                *argv, "--apply", "--resolutions", str(op / "resolutions.json"),
                "--rewrite-body", str(op / "rewrite_body.md"), "--description", DESCRIPTION,
            ]
        )  # fmt: skip
    assert rc == 0
    assert source.read_text(encoding="utf-8") != before
    assert not writes.from_modules("page_decompose.py"), writes.describe()


def test_pii_restore_apply_is_bound(tmp_path: Path) -> None:
    root = _build_fixture_repo(tmp_path)
    page = root / "wiki" / "renamed-page-new-name.md"
    with record_unbound_writes() as writes:
        rc = main(["pii-restore", "--knowledge-root", str(root), "--apply"])
    assert rc == 0
    assert "2025-08-26 05:07:15 UTC" in page.read_text(encoding="utf-8")
    assert not writes.from_modules("pii_restore.py"), writes.describe()


