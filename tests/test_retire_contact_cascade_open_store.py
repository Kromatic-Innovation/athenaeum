# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3858: the retire and contact-record cascade writers run under an open store.

Group G11 of the unbound-view inventory
(``docs/measurements/unbound-view-writes-2026-12-11.md``) is the retire and
contact-record cascade: the tombstone page edits, the contact-record retirement and
its ledger, the later-target erasure and the attribution ledger and key. Each test
below drives one entry point that reaches them (``retire`` in its delete, page-less,
tombstone and multi-target forms, ``attribution ack-observe-report`` and
``attribution place``) on a fresh knowledge root inside ``record_unbound_writes``,
asserts the write happened, and asserts no write site in the group's modules took the
unbound branch.

The cascade itself is unchanged (operator ruling on athenaeum#3858: "keep today's
cascade behaviour; the migration must not change it"): the retire tests in
``tests/test_retire_targets.py``, ``tests/test_retire_pages.py`` and
``tests/test_retire_tombstone_3560.py`` pass with their fixtures and expectations
untouched, and the scenarios below assert the same outcomes they do.

Two kinds of check keep the assertions able to fail: the negative controls hide the
owning store from every view (the recorder then sees the same run write the named
rows unbound), and ``test_the_handler_opens_the_store_itself`` shows each handler
opens the store of the knowledge root itself.

``erasure.erase_pages_and_commit`` and ``contact_index_cache.erase_contact_record``
are G11 rows with no in-tree caller (the inventory's "none found" entry point), so no
entry point here reaches them.
"""

from __future__ import annotations

import contextlib

import dataclasses
import gc
import importlib
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum.cli import main
from athenaeum.storage import facade as facade_mod
from tests.test_cmd_attribution import knowledge  # noqa: F401
from tests.test_retire_targets import _fresh_rights, _git, _retire, kr  # noqa: F401
from tests.unbound_writes import UnboundWrites, record_unbound_writes

#: The modules of the group's write sites, plus ``answers.py`` and ``pending_merges.py``
#: whose pending-file rewrites a retirement withdraws items from.
_GROUP = (
    "answers.py",
    "contact_index_cache.py",
    "contact_record_fold.py",
    "erasure.py",
    "pending_merges.py",
    "pii.py",
    "pii_attribution.py",
    "retire_targets.py",
    "retire_tombstone.py",
)


def _settle() -> None:
    """Drop every store opened so far, so only the entry point can open one."""
    with facade_mod._RETAINED_LOCK:
        facade_mod._RETAINED.clear()
    gc.collect()


@pytest.fixture(autouse=True)
def _fresh_stores() -> Iterator[None]:
    _settle()
    yield
    _settle()


def _assert_bound(writes: UnboundWrites) -> None:
    assert not writes.from_modules(*_GROUP), writes.describe()


def _sites(writes: UnboundWrites) -> set[tuple[str, str] | None]:
    return {w.site for w in writes.writes}


@pytest.fixture
def ownerless(monkeypatch: pytest.MonkeyPatch) -> None:
    """The negative control: every view resolves to no owning store.

    ``retire`` plans by reading through a store first, so stubbing the handler's
    opener alone would prove nothing; this hides the owner from the views instead,
    which is exactly the unbound branch the recorder watches.
    """
    from athenaeum.storage import wiki_dir

    original = wiki_dir.DirView._access

    def _ownerless(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        return dataclasses.replace(original(self, *args, **kwargs), facade=None)

    monkeypatch.setattr(wiki_dir.DirView, "_access", _ownerless)


# --- scenarios ------------------------------------------------------------------------
#
# Each takes the ``kr`` knowledge root of ``tests/test_retire_targets.py`` (a git
# repository with person pages and contact records) and returns the argv, the
# inventory rows the run reaches, and a check of the outcome.

Scenario = tuple[list[str], set[tuple[str, str]], Callable[[], None]]


def _retire_argv(root: Path, *extra: str) -> list[str]:
    return [
        "retire", "--path", str(root), "--cache-dir", str(root.parent / "cache"),
        "--backend", "fts5", "--reason", "stale test data", *extra,
    ]  # fmt: skip


def _retire_page_and_contact(root: Path) -> Scenario:
    def _check() -> None:
        assert not (root / "wiki" / "aaaa1111-alpha.md").exists()
        assert not (root / "excluded" / "aaaa1111.md").exists()

    argv = _retire_argv(root, "--uids", "aaaa1111", "--apply")
    rows = {("pii.py", "retire_contact_record"), ("pii.py", "_append_jsonl_line")}
    return argv, rows, _check


def _retire_pageless(root: Path) -> Scenario:
    def _check() -> None:
        assert not (root / "excluded" / "cccc3333.md").exists()

    return _retire_argv(root, "--pageless", "--apply"), set(), _check


def _retire_tombstone(root: Path) -> Scenario:
    def _check() -> None:
        text = (root / "wiki" / "aaaa1111-alpha.md").read_text(encoding="utf-8")
        assert "status: retired" in text or "retired" in text

    argv = _retire_argv(root, "--mode", "tombstone", "--uids", "aaaa1111", "--apply")
    return argv, {("retire_tombstone.py", "_edit_page")}, _check


def _retire_multi_target(root: Path) -> Scenario:
    """A field rule with a later target: the retirement erases the record there too."""
    uid = "eeee5555"
    config = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    vault = {"backing_store": "markdown", "corpus_policy": {"embedded": False,
             "recallable": False, "merge_eligible": False}, "sensitive": True}  # fmt: skip
    config["storage"]["adapters"]["vault_a"] = {**vault, "surface_root": "vault_a"}
    config["storage"]["adapters"]["vault_b"] = {**vault, "surface_root": "vault_b"}
    config["storage"]["routes"] = [
        {"page_type": "person", "fields": ["emails"], "to": ["vault_a", "vault_b"]}
    ]
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    (root / "wiki" / f"{uid}-erin.md").write_text(
        f"---\nuid: {uid}\nname: Erin\ntype: person\n---\n\nErin body.\n", encoding="utf-8"
    )
    for name in ("vault_a", "vault_b"):
        (root / name).mkdir()
        (root / name / f"{uid}.md").write_text(f"---\nuid: {uid}\n---\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "multi-target")

    def _check() -> None:
        assert not (root / "vault_b" / f"{uid}.md").exists()

    argv = _retire_argv(root, "--uids", uid, "--apply")
    return argv, {("retire_targets.py", "_erase_secondary_targets")}, _check


_SCENARIOS: dict[str, Callable[[Path], Scenario]] = {
    "retire-page-and-contact": _retire_page_and_contact,
    "retire-pageless": _retire_pageless,
    "retire-tombstone": _retire_tombstone,
    "retire-multi-target": _retire_multi_target,
}


@pytest.mark.parametrize("name", sorted(_SCENARIOS))
def test_retire_writes_the_group_rows_bound(name: str, kr: Path) -> None:  # noqa: F811
    argv, _rows, check = _SCENARIOS[name](kr)
    _settle()
    with record_unbound_writes() as writes:
        assert main(argv) == 0
    check()
    _assert_bound(writes)


@pytest.mark.parametrize("name", sorted(n for n, f in _SCENARIOS.items() if n != "retire-pageless"))
def test_negative_control_the_retire_run_reaches_the_rows_unbound(
    name: str,
    kr: Path,  # noqa: F811
    ownerless: None,
) -> None:
    argv, rows, _check = _SCENARIOS[name](kr)
    # The refusal is live (athenaeum#3646): with no store owning the views, the run is
    # refused at its first store write and stops there. Every row being bound is now
    # enforced by the positive tests (an unbound row raises); the control shows the
    # scenario reaches store writes and that the refusal stops it.
    with record_unbound_writes() as writes, contextlib.suppress(Exception):
        main(argv)
    assert writes.refused, f"{name} was not refused:\n{writes.describe()}"


def test_retire_cascade_outcome_is_unchanged(kr: Path, tmp_path: Path) -> None:  # noqa: F811
    """The page and its own contact record go in one commit, as before the store opened."""
    from athenaeum import pii

    before = _git(kr, "rev-list", "--count", "HEAD").stdout.strip()
    assert _retire(kr, tmp_path, "--uids", "aaaa1111", "--apply") == 0
    assert pii.resolve_contact_record_for_uid(kr / "excluded", "aaaa1111") is None
    assert (kr / "excluded" / "bbbb2222.md").exists()  # another page's record is untouched
    assert int(_git(kr, "rev-list", "--count", "HEAD").stdout.strip()) > int(before)


# --- attribution -------------------------------------------------------------------------


def _ack_scenario(root: Path) -> tuple[list[str], Callable[[], None]]:
    from athenaeum import pii_attribution
    from athenaeum.pii import contacts_surface_root
    from athenaeum.storage import load_config

    from athenaeum.store_decisions import open_store_scope

    contacts = contacts_surface_root(root, load_config(root))
    # Seeding the report is a store write of its own (athenaeum#3646).
    with open_store_scope(root):
        report = pii_attribution.append_attribution_observe_report(
            contacts, per_class_shadow_counts={}, model_by_class={}, prompt_sha256_by_class={}
        )

    def _check() -> None:
        acks = pii_attribution.read_attribution_observe_report_acks(contacts)
        assert [a.report_id for a in acks] == [report.report_id]

    argv = ["attribution", "ack-observe-report", report.report_id, "--path", str(root)]
    return argv, _check


def test_attribution_ack_observe_report_bound(kr: Path) -> None:  # noqa: F811
    argv, check = _ack_scenario(kr)
    _settle()
    with record_unbound_writes() as writes:
        assert main(argv) == 0
    check()
    _assert_bound(writes)


def test_attribution_ack_negative_control_reaches_the_ledger_row(
    kr: Path,  # noqa: F811
    request: pytest.FixtureRequest,
) -> None:
    argv, _check = _ack_scenario(kr)  # seeded under the store, before its owner is hidden
    request.getfixturevalue("ownerless")
    # The refusal is live (athenaeum#3646): with no store owning the views, the run is
    # refused at its first store write and stops there. Every row being bound is now
    # enforced by the positive tests (an unbound row raises); the control shows the
    # scenario reaches store writes and that the refusal stops it.
    with record_unbound_writes() as writes, contextlib.suppress(Exception):
        main(argv)
    assert writes.refused, writes.describe()


def test_attribution_place_bound(knowledge: Path) -> None:  # noqa: F811
    from tests.test_cmd_attribution import _OWNER_UID, _place, _record_for, _suspect_id

    suspect_id = _suspect_id(knowledge)
    _settle()
    with record_unbound_writes() as writes:
        assert _place(knowledge, suspect_id, f"other:{_OWNER_UID}") == 0
    assert _record_for(knowledge, _OWNER_UID)
    _assert_bound(writes)


# --- the handlers open the store themselves --------------------------------------------


def _spy_on_facade_for(monkeypatch: pytest.MonkeyPatch, module: str) -> list[Path]:
    from athenaeum import storage

    opened: list[Path] = []
    real = storage.facade_for

    def _spy(knowledge_root: Any, config: Any = None) -> Any:
        opened.append(Path(knowledge_root).resolve())
        return real(knowledge_root, config)

    monkeypatch.setattr(importlib.import_module(module), "facade_for", _spy)
    return opened


@pytest.mark.parametrize("name", ["retire-page-and-contact", "retire-tombstone"])
def test_retire_opens_the_store_itself_on_apply_only(
    name: str,
    kr: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = _spy_on_facade_for(monkeypatch, "athenaeum._cmd_retire")
    argv, _rows, _check = _SCENARIOS[name](kr)
    assert main([a for a in argv if a != "--apply"]) == 2
    assert opened == []
    assert main(argv) == 0
    assert opened == [kr.resolve()]


def test_attribution_ack_opens_the_store_itself(
    kr: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = _spy_on_facade_for(monkeypatch, "athenaeum._cmd_attribution")
    argv, _check = _ack_scenario(kr)
    assert main(argv) == 0
    assert kr.resolve() in opened


def test_json_ack_output_is_unchanged(kr: Path, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    argv, _check = _ack_scenario(kr)
    assert main([*argv, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"ack_id", "report_id", "ts"}
