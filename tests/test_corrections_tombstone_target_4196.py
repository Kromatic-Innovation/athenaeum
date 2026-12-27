# SPDX-License-Identifier: Apache-2.0
"""A correction never lands on a folded, superseded or retired page (athenaeum#4196)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import corrections, corrections_registry
from athenaeum._cmd_pending import _FoldPageLookup
from athenaeum.compile_routing import CorrespondentRef, resolve_correspondent_page
from athenaeum.librarian import _run_correction_phase
from athenaeum.models import parse_frontmatter, render_frontmatter, slugify, stamp_tombstone
from athenaeum.retire_tombstone import retire_text
from athenaeum.storage import content_reader_for, dir_view, facade_for, load_entity_index
from athenaeum.supersession import (
    SUPERSESSION_APPLIED,
    SupersessionDecision,
    enact_supersession,
)
from athenaeum.verdicts import page_id_for_path
from tests.test_corrections_pending_value_ref import VALUE as VAULT_VALUE
from tests.test_corrections_pending_value_ref import (
    _answer,
    _batch_file,
    _entries,
    _escalate,
)
from tests.test_corrections_pending_value_ref import _config as _vault_config
from tests.test_corrections_pending_value_ref import _seed as _seed_vault
from tests.test_corrections_withheld_value import (
    OTHER_UID,
    ROUTE_WHOLE,
    UID,
    _outcome,
)
from tests.test_corrections_withheld_value import _config as _withheld_config
from tests.test_corrections_withheld_value import _seed as _seed_withheld
from tests.test_corrections_withheld_value import _store as _store_withheld
from tests.test_ingest_answers_pass_4184 import (
    CONFIG,
    HANDLE_KEY,
    _block,
    _pending,
    _run,
)
from tests.test_librarian_corrections import _batch, _make_ctx

DEAD = "u1-old-name"
LIVE = "u2-new-name"


def _write(wiki: Path, stem: str, *, extra: dict[str, Any] | None = None,
           page_type: str = "person", name: str | None = None) -> Path:
    uid = stem.split("-")[0]
    meta = {"uid": uid, "type": page_type, "name": name or stem, **(extra or {})}
    path = wiki / f"{stem}.md"
    path.write_text(render_frontmatter(meta) + f"Body of {stem}.\n", encoding="utf-8")
    return path


def _wiki(root: Path) -> Path:
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    (root / "raw").mkdir()
    return wiki


def _fold(path: Path, into: str) -> None:
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    path.write_text(render_frontmatter(stamp_tombstone(meta, into)) + body, encoding="utf-8")


def _retire(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    path.write_text(retire_text(text, "out of scope", "2026-01-01T00:00:00Z"), encoding="utf-8")


def _supersede(root: Path, loser: Path, winner_id: str) -> None:
    decision = SupersessionDecision(
        action=SUPERSESSION_APPLIED,
        winner_id=winner_id,
        loser_id=loser.stem,
        located_passages=["Body"],
        conditions={},
        blocked_by=[],
        reason="test",
    )
    enact_supersession(
        decision, loser_path=loser, winner_id=winner_id, store=facade_for(root, {})
    )


def _title(path: Path) -> str | None:
    meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
    return meta.get("current_title")


def _carry(page: Path, value: str) -> None:
    """Give *page* the handle a compiled registry lists for it."""
    meta, body = parse_frontmatter(page.read_text(encoding="utf-8"))
    page.write_text(render_frontmatter({**meta, HANDLE_KEY: [value]}) + body, encoding="utf-8")


def _pair(root: Path, state: str) -> tuple[Path, Path]:
    wiki = _wiki(root)
    dead = _write(wiki, DEAD)
    live = _write(wiki, LIVE)
    if state == "folded":
        _fold(dead, LIVE)
    elif state == "superseded":
        _supersede(root, dead, LIVE)
    else:
        _retire(dead)
    return dead, live


def _held_reason(root: Path, target: dict[str, Any]) -> str:
    """The reason the resolver gives for holding *target*."""
    store = facade_for(root, CONFIG)
    index = load_entity_index(store, reader=content_reader_for(root, CONFIG))
    resolution = corrections.resolve_target_for_apply(
        target,
        index=index,
        registry_entities=corrections_registry.load_registry(store),
        store=store,
        config=CONFIG,
    )
    assert resolution.kind == "unresolvable"
    return resolution.reason or ""


def _ratify(root: Path, target: dict[str, Any]) -> Any:
    _pending(root / "wiki", [_block(1, target)])
    return _run(root)


# -- ratified corrections, through ingest-answers -----------------------------


def test_ratified_correction_follows_to_the_surviving_page(tmp_path: Path) -> None:
    dead, live = _pair(tmp_path, "folded")
    before = dead.read_bytes()

    report = _ratify(tmp_path, {"uid": "u1"})

    assert dead.read_bytes() == before
    assert _title(live) == "VP"
    assert (report.corrections_applied, report.held) == (1, 0)


def test_ratified_correction_to_a_superseded_page_is_held(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    alice = _write(wiki, "u1-alice-smith", name="Alice Smith")
    bob = _write(wiki, "u2-bob-jones", name="Bob Jones")
    _supersede(tmp_path, alice, page_id_for_path(bob))
    before = (alice.read_bytes(), bob.read_bytes())

    report = _ratify(tmp_path, {"uid": "u1"})

    assert (alice.read_bytes(), bob.read_bytes()) == before
    assert (report.corrections_applied, report.held) == (0, 1)
    reason = _held_reason(tmp_path, {"uid": "u1"})
    assert "u1-alice-smith.md is superseded" in reason and "u2-bob-jones.md" in reason


def test_a_fold_that_ends_at_a_superseded_page_is_held(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    a, b, c = (_write(wiki, s) for s in ("a1-one", "b1-two", "c1-three"))
    _fold(a, b.stem)
    _supersede(tmp_path, b, page_id_for_path(c))
    before = (a.read_bytes(), b.read_bytes(), c.read_bytes())

    assert _ratify(tmp_path, {"uid": "a1"}).held == 1
    assert (a.read_bytes(), b.read_bytes(), c.read_bytes()) == before


def test_a_retired_page_that_was_folded_is_held(tmp_path: Path) -> None:
    dead, live = _pair(tmp_path, "folded")
    _retire(dead)
    before = (dead.read_bytes(), live.read_bytes())

    assert _ratify(tmp_path, {"uid": "u1"}).held == 1
    assert (dead.read_bytes(), live.read_bytes()) == before


def test_ratified_correction_to_a_retired_page_is_held(tmp_path: Path) -> None:
    dead, live = _pair(tmp_path, "retired")
    before = (dead.read_bytes(), live.read_bytes())

    report = _ratify(tmp_path, {"uid": "u1"})

    assert (dead.read_bytes(), live.read_bytes()) == before
    assert (report.corrections_applied, report.held) == (0, 1)
    reason = _held_reason(tmp_path, {"uid": "u1"})
    assert f"{DEAD}.md is retired" in reason


@pytest.mark.parametrize(
    "target",
    [
        {"type": "person", "name": DEAD},
        {"type": "person", "handle": {HANDLE_KEY: "h1"}},
    ],
    ids=["name", "handle"],
)
def test_name_and_handle_targets_follow_too(tmp_path: Path, target: dict[str, Any]) -> None:
    dead, live = _pair(tmp_path, "folded")
    _carry(dead, "h1")
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"u1": {"handles": {HANDLE_KEY: "h1"}}}}), encoding="utf-8"
    )
    before = dead.read_bytes()

    assert _ratify(tmp_path, target).corrections_applied == 1
    assert dead.read_bytes() == before
    assert _title(live) == "VP"


def test_a_handle_held_by_the_folded_page_and_its_survivor_applies(tmp_path: Path) -> None:
    dead, live = _pair(tmp_path, "folded")
    _carry(dead, "h1")
    _carry(live, "h1")
    entry = {"handles": {HANDLE_KEY: "h1"}}
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"u1": entry, "u2": entry}}), encoding="utf-8"
    )
    before = dead.read_bytes()

    report = _ratify(tmp_path, {"type": "person", "handle": {HANDLE_KEY: "h1"}})

    assert report.corrections_applied == 1
    assert dead.read_bytes() == before
    assert _title(live) == "VP"


def test_a_fold_chain_resolves_to_the_final_live_page(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    a, b, c = (_write(wiki, s) for s in ("a1-one", "b1-two", "c1-three"))
    _fold(a, b.stem)
    _fold(b, c.stem)
    before = (a.read_bytes(), b.read_bytes())

    assert _ratify(tmp_path, {"uid": "a1"}).corrections_applied == 1
    assert (a.read_bytes(), b.read_bytes()) == before
    assert _title(c) == "VP"


def test_a_cycle_is_held(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    a, b = (_write(wiki, s) for s in ("a1-one", "b1-two"))
    _fold(a, b.stem)
    _fold(b, a.stem)
    before = (a.read_bytes(), b.read_bytes())

    report = _ratify(tmp_path, {"uid": "a1"})

    assert (a.read_bytes(), b.read_bytes()) == before
    assert (report.corrections_applied, report.held) == (0, 1)
    reason = _held_reason(tmp_path, {"uid": "a1"})
    assert "cycle" in reason and "a1-one.md" in reason and "b1-two.md" in reason


def test_a_fold_into_a_retired_page_is_held(tmp_path: Path) -> None:
    dead, live = _pair(tmp_path, "folded")
    _retire(live)
    before = (dead.read_bytes(), live.read_bytes())

    assert _ratify(tmp_path, {"uid": "u1"}).held == 1
    assert (dead.read_bytes(), live.read_bytes()) == before


def test_a_pointer_to_a_missing_page_is_held(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    dead = _write(wiki, DEAD)
    _fold(dead, "u9-gone")
    before = dead.read_bytes()

    assert _ratify(tmp_path, {"uid": "u1"}).held == 1
    assert dead.read_bytes() == before
    reason = _held_reason(tmp_path, {"uid": "u1"})
    assert f"{DEAD}.md" in reason and "u9-gone" in reason


def test_a_pointer_naming_two_live_pages_is_held(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    dead = _write(wiki, DEAD)
    one, two = _write(wiki, "u2-jane"), _write(wiki, "u3-jane")
    _fold(dead, "jane")
    before = (dead.read_bytes(), one.read_bytes(), two.read_bytes())

    assert _ratify(tmp_path, {"uid": "u1"}).held == 1
    assert (dead.read_bytes(), one.read_bytes(), two.read_bytes()) == before
    reason = _held_reason(tmp_path, {"uid": "u1"})
    assert "more than one" in reason and "u2-jane.md" in reason and "u3-jane.md" in reason


def test_a_bare_slug_pointer_skips_the_page_it_is_on(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    dead = _write(wiki, "u1-jane")
    live = _write(wiki, "u2-jane")
    _fold(dead, "jane")

    assert _ratify(tmp_path, {"uid": "u1"}).corrections_applied == 1
    assert _title(live) == "VP" and _title(dead) is None


def test_a_bare_pointer_with_a_dead_candidate_is_held(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    dead = _write(wiki, "u1-jane-old", name="Jane (old)")
    intended = _write(wiki, "u2-jane", name="Jane")
    other = _write(wiki, "u3-jane", name="Jane")
    _fold(dead, "jane")
    _retire(intended)
    before = (dead.read_bytes(), intended.read_bytes(), other.read_bytes())

    assert _ratify(tmp_path, {"uid": "u1"}).held == 1
    assert (dead.read_bytes(), intended.read_bytes(), other.read_bytes()) == before
    reason = _held_reason(tmp_path, {"uid": "u1"})
    assert "u2-jane.md" in reason and "u3-jane.md" in reason


def test_a_pointer_by_comparator_id_finds_the_file_as_the_fold_applier_does(
    tmp_path: Path,
) -> None:
    wiki = _wiki(tmp_path)
    dead = _write(wiki, DEAD)
    live = wiki / "Foo Bar.md"
    live.write_text("---\nuid: f1\ntype: person\nname: Foo Bar\n---\nB\n", encoding="utf-8")
    assert page_id_for_path(live) == "foo-bar" == slugify(live.stem)
    assert _FoldPageLookup().name_of(dir_view(wiki), "foo-bar") == live.name
    _fold(dead, "foo-bar")

    assert _ratify(tmp_path, {"uid": "u1"}).corrections_applied == 1
    assert _title(live) == "VP"


def test_two_files_claiming_the_pointer_id_are_held(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    dead = _write(wiki, DEAD)
    live = wiki / "Foo Bar.md"
    live.write_text("---\nuid: f1\ntype: person\nname: Foo Bar\n---\nB\n", encoding="utf-8")
    twin = wiki / "foo-bar.md"
    twin.write_text("---\nuid: f2\ntype: person\nname: Other\n---\nB\n", encoding="utf-8")
    _fold(dead, "foo-bar")
    before = (live.read_bytes(), twin.read_bytes())

    assert _ratify(tmp_path, {"uid": "u1"}).held == 1
    assert (live.read_bytes(), twin.read_bytes()) == before


def test_a_folded_into_name_pointer_is_followed(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    dead = _write(wiki, DEAD)
    live = _write(wiki, "u2-renamed-file", name="Jane Doe")
    _fold(dead, "Jane Doe")

    assert _ratify(tmp_path, {"uid": "u1"}).corrections_applied == 1
    assert _title(live) == "VP"


@pytest.mark.parametrize(
    "target",
    [
        {"uid": "u1"},
        {"type": "person", "name": DEAD},
        {"type": "person", "handle": {HANDLE_KEY: "h1"}},
    ],
    ids=["uid", "name", "handle"],
)
def test_a_survivor_of_another_type_is_held(tmp_path: Path, target: dict[str, Any]) -> None:
    wiki = _wiki(tmp_path)
    dead = _write(wiki, DEAD)
    live = _write(wiki, LIVE, page_type="company")
    _fold(dead, LIVE)
    _carry(dead, "h1")
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"u1": {"handles": {HANDLE_KEY: "h1"}}}}), encoding="utf-8"
    )
    before = (dead.read_bytes(), live.read_bytes())

    assert _ratify(tmp_path, target).held == 1
    assert (dead.read_bytes(), live.read_bytes()) == before
    reason = _held_reason(tmp_path, target)
    assert f"{DEAD}.md" in reason and f"{LIVE}.md" in reason and "company" in reason


@pytest.mark.parametrize("state", ["live", "folded"])
def test_a_registry_handle_of_another_declared_type_does_not_resolve(
    tmp_path: Path, state: str
) -> None:
    dead, _live = _pair(tmp_path, "folded")
    uid = "u1" if state == "folded" else "u2"
    store = facade_for(tmp_path, {})
    index = load_entity_index(store, reader=content_reader_for(tmp_path, {}))

    assert (
        corrections.resolve_target(
            {"type": "company", "handle": {HANDLE_KEY: "h1"}},
            index=index,
            registry_entities={uid: {"handles": {HANDLE_KEY: "h1"}}},
            store=store,
            config={},
        )
        is None
    )


def test_a_chain_may_not_end_at_a_file_that_is_no_entity_page(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    dead = _write(wiki, DEAD)
    plain = wiki / "plain.md"
    plain.write_text("Notes.\n", encoding="utf-8")
    _fold(dead, "plain")

    assert _ratify(tmp_path, {"uid": "u1"}).held == 1
    assert plain.read_text(encoding="utf-8") == "Notes.\n"
    assert "not an entity page" in _held_reason(tmp_path, {"uid": "u1"})


def test_a_shared_handle_with_one_unresolved_end_is_held(tmp_path: Path) -> None:
    dead, live = _pair(tmp_path, "folded")
    other = _write(tmp_path / "wiki", "u3-other")
    _retire(other)
    entry = {"handles": {HANDLE_KEY: "h1"}}
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"u1": entry, "u2": entry, "u3": entry}}), encoding="utf-8"
    )
    before = (dead.read_bytes(), live.read_bytes(), other.read_bytes())

    report = _ratify(tmp_path, {"type": "person", "handle": {HANDLE_KEY: "h1"}})

    assert report.held == 1
    assert (dead.read_bytes(), live.read_bytes(), other.read_bytes()) == before


def test_the_dead_page_check_reads_the_dry_run_overlay(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    page = _write(wiki, DEAD)
    _write(wiki, LIVE)
    store = facade_for(tmp_path, {})
    index = load_entity_index(store, reader=content_reader_for(tmp_path, {}))
    overlay = {page: ({"uid": "u1", "type": "person", "status": "retired"}, "")}

    landed = corrections._follow_dead_page(page, index=index, dry_run_pages=overlay)

    assert landed.path is None and landed.named == page


@pytest.mark.parametrize("state", ["folded", "superseded"])
def test_a_page_that_dies_between_resolution_and_write_is_resolved_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    wiki = _wiki(tmp_path)
    dead, live = _write(wiki, DEAD), _write(wiki, LIVE)
    store = facade_for(tmp_path, CONFIG)
    index = load_entity_index(store, reader=content_reader_for(tmp_path, CONFIG))
    real = corrections.resolve_target_for_apply
    before: list[bytes] = []

    def resolve(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        if not before:
            if state == "folded":
                _fold(dead, LIVE)
            else:
                _supersede(tmp_path, dead, LIVE)
            before.append(dead.read_bytes())
        return found

    monkeypatch.setattr(corrections, "resolve_target_for_apply", resolve)
    result = corrections.process_correction_record(
        {"record": "correction", "target": {"uid": "u1"}, "op": "set",
         "field": "current_title", "value": "VP", "source": "user:x",
         "observed_at": "2026-01-01"},
        {"schema_version": 1, "submitter": None, "defaults": {}},
        index=index,
        store=store,
        registry_entities={},
        config=CONFIG,
        ratified_source="user:x",
    )

    assert dead.read_bytes() == before[0]
    expected = ("applied", "VP") if state == "folded" else ("raised-tier", None)
    assert (result.disposition, _title(live)) == expected


@pytest.mark.parametrize(
    "state,expected",
    [("live", DEAD), ("folded", LIVE), ("superseded", DEAD), ("retired", DEAD)],
)
def test_the_correspondent_page_of_a_dead_contact(
    tmp_path: Path, state: str, expected: str
) -> None:
    if state == "live":
        wiki = _wiki(tmp_path)
        _write(wiki, DEAD)
    else:
        _pair(tmp_path, state)
    contacts = tmp_path / "contacts"
    contacts.mkdir()
    (contacts / "u1.md").write_text(
        "---\nuid: u1\nemails:\n  - a@example.org\n---\n", encoding="utf-8"
    )
    cfg = {
        "storage": {
            "adapters": {"vault": {"backing_store": "markdown", "surface_root": "contacts"}},
            "mapping": {"pii": "vault"},
        }
    }
    store = facade_for(tmp_path, cfg)
    index = load_entity_index(store, reader=content_reader_for(tmp_path, cfg))

    page = resolve_correspondent_page(
        CorrespondentRef(address="a@example.org"), index=index, store=store, config=cfg
    )

    assert page is not None and page.stem == expected


@pytest.mark.parametrize("state", ["superseded", "retired"])
def test_a_withheld_value_for_a_superseded_or_retired_uid_stays_there(
    tmp_path: Path, state: str
) -> None:
    _pair(tmp_path, state)
    store = facade_for(tmp_path, {})
    index = load_entity_index(store, reader=content_reader_for(tmp_path, {}))
    kwargs: dict[str, Any] = {
        "index": index, "registry_entities": {}, "store": store, "config": {}
    }

    assert corrections._withheld_target_uid({"uid": "u1"}, **kwargs) == "u1"
    assert corrections._withheld_redirect({"uid": "u1"}, **kwargs) is None


@pytest.mark.parametrize("state", ["live", "superseded", "folded"])
def test_the_vault_entry_records_a_redirected_withheld_value(
    tmp_path: Path, content_reader: Any, state: str
) -> None:
    _seed_withheld(tmp_path, UID, OTHER_UID)
    page = tmp_path / "wiki" / f"{UID}.md"
    if state == "folded":
        _fold(page, OTHER_UID)
    elif state == "superseded":
        _supersede(tmp_path, page, OTHER_UID)
    config = _withheld_config(ROUTE_WHOLE)
    outcome = _outcome(tmp_path, config, {"uid": UID}, content_reader=content_reader)

    _store_withheld(tmp_path, config, outcome, content_reader=content_reader)

    home = OTHER_UID if state == "folded" else UID
    meta, _ = parse_frontmatter(
        (tmp_path / "vault" / f"{home}.md").read_text(encoding="utf-8")
    )
    (entry,) = meta["sections"]["withheld_corrections"].values()
    expected = {"uid": UID, "page": page.name} if state == "folded" else None
    assert entry.get("redirected_from") == expected


def test_two_blocks_in_one_pass_both_land_on_the_survivor(tmp_path: Path) -> None:
    dead, live = _pair(tmp_path, "folded")
    before = dead.read_bytes()
    _pending(
        tmp_path / "wiki",
        [
            _block(1, {"uid": "u1"}),
            _block(2, {"uid": "u2"}, field="aliases", op="add", value="Nn"),
        ],
    )

    assert _run(tmp_path).corrections_applied == 2
    meta, _ = parse_frontmatter(live.read_text(encoding="utf-8"))
    assert meta["current_title"] == "VP" and meta["aliases"] == ["Nn"]
    assert dead.read_bytes() == before


def test_a_live_page_is_corrected_as_before(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    live = _write(wiki, LIVE)
    store = facade_for(tmp_path, CONFIG)
    index = load_entity_index(store, reader=content_reader_for(tmp_path, CONFIG))

    result = corrections.process_correction_record(
        {"record": "correction", "target": {"uid": "u2"}, "op": "set",
         "field": "current_title", "value": "VP", "source": "user:x",
         "observed_at": "2026-01-01"},
        {"schema_version": 1, "submitter": None, "defaults": {}},
        index=index,
        store=store,
        registry_entities={},
        config=CONFIG,
        ratified_source="user:x",
    )

    assert (result.disposition, result.reason) == (
        "applied",
        "no incumbent value for this field; not a conflict (§4)",
    )
    assert result.entity_path == live
    assert _title(live) == "VP"


def test_the_result_names_both_pages(tmp_path: Path) -> None:
    _dead, live = _pair(tmp_path, "folded")
    store = facade_for(tmp_path, CONFIG)
    index = load_entity_index(store, reader=content_reader_for(tmp_path, CONFIG))

    result = corrections.process_correction_record(
        {"record": "correction", "target": {"uid": "u1"}, "op": "set",
         "field": "current_title", "value": "VP", "source": "user:x",
         "observed_at": "2026-01-01"},
        {"schema_version": 1, "submitter": None, "defaults": {}},
        index=index,
        store=store,
        registry_entities={},
        config=CONFIG,
        ratified_source="user:x",
    )

    assert result.entity_path == live
    assert f"{DEAD}.md" in result.reason and f"{LIVE}.md" in result.reason


def test_an_email_target_on_a_folded_page_follows(tmp_path: Path) -> None:
    dead, live = _pair(tmp_path, "folded")
    contacts = tmp_path / "contacts"
    contacts.mkdir()
    (contacts / "u1.md").write_text(
        "---\nuid: u1\nemails:\n  - a@example.org\n---\n", encoding="utf-8"
    )
    cfg = {
        **CONFIG,
        "storage": {
            "adapters": {
                "vault": {"backing_store": "markdown", "surface_root": "contacts"}
            },
            "mapping": {"pii": "vault"},
        },
    }
    store = facade_for(tmp_path, cfg)
    index = load_entity_index(store, reader=content_reader_for(tmp_path, cfg))
    before = dead.read_bytes()

    path = corrections.resolve_target(
        {"type": "person", "handle": {"email": "a@example.org"}},
        index=index,
        registry_entities={},
        store=store,
        config=cfg,
    )

    assert path == live
    assert dead.read_bytes() == before


def test_a_withheld_value_for_a_folded_uid_is_kept_with_the_survivor(tmp_path: Path) -> None:
    _pair(tmp_path, "folded")
    store = facade_for(tmp_path, {})
    index = load_entity_index(store, reader=content_reader_for(tmp_path, {}))

    def uid_for(uid: str) -> str | None:
        return corrections._withheld_target_uid(
            {"uid": uid}, index=index, registry_entities={}, store=store, config={}
        )

    assert (uid_for("u1"), uid_for("u2"), uid_for("vault-only")) == ("u2", "u2", "vault-only")


def test_a_withheld_value_for_a_retired_name_target_keeps_its_uid(tmp_path: Path) -> None:
    _pair(tmp_path, "retired")
    store = facade_for(tmp_path, {})
    index = load_entity_index(store, reader=content_reader_for(tmp_path, {}))

    assert corrections._withheld_target_uid(
        {"type": "person", "name": DEAD},
        index=index,
        registry_entities={},
        store=store,
        config={},
    ) == "u1"


def test_a_vault_value_asked_after_the_fold_is_applied_to_the_survivor(tmp_path: Path) -> None:
    _seed_vault(tmp_path)
    _write(tmp_path / "wiki", LIVE)
    (tmp_path / "vault" / "u2.md").write_text(
        "---\nuid: u2\ncurrent_title: CTO\nfield_sources:\n  current_title: 'api:apollo'\n---\n",
        encoding="utf-8",
    )
    dead = tmp_path / "wiki" / "a.md"
    _fold(dead, LIVE)
    before = (dead.read_bytes(), (tmp_path / "vault" / "person-a.md").read_bytes())
    _batch_file(tmp_path, {"uid": "person-a"})
    cfg = _vault_config()
    assert VAULT_VALUE not in _escalate(tmp_path, cfg)

    assert _answer(tmp_path, cfg, "ratify", facade_for(tmp_path, cfg)) == 1

    assert (dead.read_bytes(), (tmp_path / "vault" / "person-a.md").read_bytes()) == before
    vault, _ = parse_frontmatter((tmp_path / "vault" / "u2.md").read_text(encoding="utf-8"))
    assert vault["current_title"] == VAULT_VALUE
    assert not (vault.get("sections") or {}).get("pending_corrections")


def test_a_vault_value_asked_before_the_fold_is_applied_to_the_survivor(
    tmp_path: Path,
) -> None:
    _seed_vault(tmp_path)
    _batch_file(tmp_path, {"uid": "person-a"})
    cfg = _vault_config()
    _escalate(tmp_path, cfg)
    survivor = _write(tmp_path / "wiki", LIVE)
    dead = tmp_path / "wiki" / "a.md"
    _fold(dead, LIVE)
    before = dead.read_bytes()

    assert _answer(tmp_path, cfg, "ratify", facade_for(tmp_path, cfg)) == 1

    assert dead.read_bytes() == before
    vault, _ = parse_frontmatter((tmp_path / "vault" / "u2.md").read_text(encoding="utf-8"))
    assert vault["current_title"] == VAULT_VALUE
    assert _title(survivor) is None
    assert not _entries(tmp_path)


# -- automatic (unratified) corrections, through the batch phase --------------


@pytest.mark.parametrize("state", ["folded", "superseded", "retired"])
def test_automatic_correction_never_writes_the_dead_page(tmp_path: Path, state: str) -> None:
    dead, live = _pair(tmp_path, state)
    before = dead.read_bytes()
    cfg = {
        "librarian": {
            "corrections": {
                "fields": {"current_title": {"shape": "scalar", "writers": ["graph-writer"]}}
            }
        }
    }
    raw = tmp_path / "raw" / "graph-writer"
    raw.mkdir(parents=True)
    (raw / "20260806T030000Z-1a2b3c4d.jsonl").write_text(
        _batch({"record": "correction", "target": {"uid": "u1"}, "op": "set",
                "field": "current_title", "value": "VP", "source": "api:vendor",
                "observed_at": "2026-08-01"}),
        encoding="utf-8",
    )

    _run_correction_phase(_make_ctx(tmp_path, cfg))

    assert dead.read_bytes() == before
    assert _title(live) == ("VP" if state == "folded" else None)


# -- the shared resolver ------------------------------------------------------


@pytest.mark.parametrize("state,expected", [("folded", LIVE), ("retired", None)])
def test_resolve_target_never_returns_a_dead_page(
    tmp_path: Path, state: str, expected: str | None
) -> None:
    _pair(tmp_path, state)
    store = facade_for(tmp_path, {})
    index = load_entity_index(store, reader=content_reader_for(tmp_path, {}))

    path = corrections.resolve_target(
        {"uid": "u1"}, index=index, registry_entities={}, store=store, config={}
    )

    assert (path.stem if path else None) == expected
