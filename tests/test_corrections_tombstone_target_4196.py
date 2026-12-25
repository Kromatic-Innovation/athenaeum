# SPDX-License-Identifier: Apache-2.0
"""A correction never lands on a folded, superseded or retired page (athenaeum#4196)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import corrections
from athenaeum.librarian import _run_correction_phase
from athenaeum.models import parse_frontmatter, render_frontmatter, stamp_tombstone
from athenaeum.retire_tombstone import retire_text
from athenaeum.storage import content_reader_for, facade_for, load_entity_index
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
        registry_entities=corrections.load_registry(store),
        store=store,
        config=CONFIG,
    )
    assert resolution.kind == "unresolvable"
    return resolution.reason or ""


def _ratify(root: Path, target: dict[str, Any]) -> Any:
    _pending(root / "wiki", [_block(1, target)])
    return _run(root)


# -- ratified corrections, through ingest-answers -----------------------------


@pytest.mark.parametrize("state", ["folded", "superseded"])
def test_ratified_correction_follows_to_the_surviving_page(tmp_path: Path, state: str) -> None:
    dead, live = _pair(tmp_path, state)
    before = dead.read_bytes()

    report = _ratify(tmp_path, {"uid": "u1"})

    assert dead.read_bytes() == before
    assert _title(live) == "VP"
    assert (report.corrections_applied, report.held) == (1, 0)


def test_ratified_correction_to_a_retired_page_is_held(tmp_path: Path) -> None:
    dead, live = _pair(tmp_path, "retired")
    before = (dead.read_bytes(), live.read_bytes())

    report = _ratify(tmp_path, {"uid": "u1"})

    assert (dead.read_bytes(), live.read_bytes()) == before
    assert (report.corrections_applied, report.held) == (0, 1)
    reason = _held_reason(tmp_path, {"uid": "u1"})
    assert f"{DEAD}.md is retired" in reason and "ends nowhere" in reason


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
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"u1": {"handles": {HANDLE_KEY: "h1"}}}}), encoding="utf-8"
    )
    before = dead.read_bytes()

    assert _ratify(tmp_path, target).corrections_applied == 1
    assert dead.read_bytes() == before
    assert _title(live) == "VP"


def test_a_handle_held_by_the_folded_page_and_its_survivor_applies(tmp_path: Path) -> None:
    dead, live = _pair(tmp_path, "folded")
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


def test_folded_pages_sharing_a_bare_pointer_reach_the_one_live_page(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    one, live, three = (_write(wiki, s) for s in ("u1-jane", "u2-jane", "u3-jane"))
    _fold(one, "jane")
    _fold(three, "jane")
    before = (one.read_bytes(), three.read_bytes())

    assert _ratify(tmp_path, {"uid": "u1"}).corrections_applied == 1
    assert (one.read_bytes(), three.read_bytes()) == before
    assert _title(live) == "VP"


def test_the_comparator_supersession_id_of_a_long_filename_is_followed(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    dead = _write(wiki, DEAD)
    live = _write(wiki, "u2-" + "a-very-long-page-name-" * 4 + "end")
    winner_id = page_id_for_path(live)
    assert winner_id != live.stem
    _supersede(tmp_path, dead, winner_id)

    assert _ratify(tmp_path, {"uid": "u1"}).corrections_applied == 1
    assert _title(live) == "VP"


def test_a_superseded_by_name_pointer_is_followed(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    dead = _write(wiki, DEAD)
    live = _write(wiki, "u2-renamed-file", name="Jane Doe")
    _supersede(tmp_path, dead, "Jane Doe")

    assert _ratify(tmp_path, {"uid": "u1"}).corrections_applied == 1
    assert _title(live) == "VP"


def test_a_survivor_of_another_type_is_held(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    dead = _write(wiki, DEAD)
    live = _write(wiki, LIVE, page_type="company")
    _fold(dead, LIVE)
    before = (dead.read_bytes(), live.read_bytes())

    assert _ratify(tmp_path, {"type": "person", "name": DEAD}).held == 1
    assert (dead.read_bytes(), live.read_bytes()) == before
    reason = _held_reason(tmp_path, {"type": "person", "name": DEAD})
    assert f"{DEAD}.md" in reason and f"{LIVE}.md" in reason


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
    assert _title(live) == (None if state == "retired" else "VP")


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
