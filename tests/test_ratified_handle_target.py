# SPDX-License-Identifier: Apache-2.0
"""A handle target finds a page written since the registry was compiled."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from athenaeum import corrections, corrections_registry
from athenaeum.cli import main
from athenaeum.corrections import process_correction_record
from athenaeum.corrections_registry import load_target_registry
from athenaeum.librarian import _run_correction_phase
from athenaeum.models import parse_frontmatter
from athenaeum.storage import facade_for
from tests.store_support import wiki_index
from tests.test_ingest_answers_pass_4184 import CONFIG, _block, _pending, _run, _seed
from tests.test_librarian_corrections import _batch, _make_ctx

KEY = "apollo_organization_id"
CFG: dict[str, Any] = {
    "librarian": {
        "corrections": {
            "fields": {
                **CONFIG["librarian"]["corrections"]["fields"],
                "name": {"shape": "scalar", "writers": ["svc"]},
            }
        }
    }
}
# An id that reads as a number in places, and one that is all digits.
IDS = ["54e1f00d0000000000000abc", "123456789012345678901234"]


def _company(wiki: Path, ident: str, uid: str = "c0ffee0000000001", extra: str = "") -> Path:
    """A page as an earlier correction from the writer left it: named by its id."""
    path = wiki / f"{uid}-{ident}.md"
    path.write_text(
        f"---\nuid: {uid}\ntype: company\nname: '{ident}'\nsource: api:vendor\n"
        f"{KEY}: '{ident}'\nfield_sources:\n  {KEY}: api:vendor\n"
        f"created: '2026-04-01'\nupdated: '2026-04-01'\n{extra}---\n",
        encoding="utf-8",
    )
    return path


def _held_name(wiki: Path, ident: str) -> Path:
    target = {"handle": {KEY: ident}, "type": "company"}
    return _pending(wiki, [_block(1, target, field="name", value="Zebra Works")])


def _name(path: Path) -> str:
    return str(parse_frontmatter(path.read_text(encoding="utf-8"))[0]["name"])


@pytest.mark.parametrize("registry", ["no registry", "a registry without it", "a person only"])
@pytest.mark.parametrize("ident", IDS)
def test_a_ratified_correction_reaches_a_page_the_registry_does_not_list(
    tmp_path: Path, registry: str, ident: str
) -> None:
    wiki = _seed(tmp_path, pages=2)
    page = _company(wiki, ident)
    # A person page naming the same organisation.
    person = wiki / "p1-person-1.md"
    text = person.read_text(encoding="utf-8")
    person.write_text(text.replace("type: person\n", f"type: person\n{KEY}: '{ident}'\n"))
    if registry != "no registry":
        entities = {}
        if registry == "a person only":
            entities = {"p1": {"type": "person", "name": "P", "handles": {KEY: ident}}}
        (tmp_path / "registry.json").write_text(json.dumps({"entities": entities}))
    pending = _held_name(wiki, ident)

    report = _run(tmp_path, CFG)

    assert (report.held, report.corrections_applied) == (0, 1)
    assert _name(page) == "Zebra Works"
    assert len(list(wiki.glob("*.md"))) == 5  # two people, the company, queue, archive
    assert "[x]" not in pending.read_text(encoding="utf-8")


def test_a_block_already_held_is_applied_by_the_next_pass(tmp_path: Path) -> None:
    wiki = _seed(tmp_path, pages=2)
    pending = _held_name(wiki, IDS[0])
    first = _run(tmp_path, CFG)
    assert first.held == 1
    assert "no longer resolves" in pending.read_text(encoding="utf-8")
    page = _company(wiki, IDS[0])

    second = _run(tmp_path, CFG)

    assert (second.held, second.corrections_applied) == (0, 1)
    assert _name(page) == "Zebra Works"


def test_two_company_pages_of_one_id_stay_held(tmp_path: Path) -> None:
    wiki = _seed(tmp_path, pages=2)
    one = _company(wiki, IDS[0])
    two = _company(wiki, IDS[0], uid="c0ffee0000000002")
    _held_name(wiki, IDS[0])

    report = _run(tmp_path, CFG)

    assert report.held == 1
    assert _name(one) == _name(two) == IDS[0]


def _send(tmp_path: Path, content_reader: Any, field: str, value: Any) -> Any:
    """One correction by handle, as a later batch of the same writer sends it."""
    record = {
        "record": "correction",
        "target": {"handle": {KEY: IDS[0]}, "type": "company"},
        "op": "set",
        "field": field,
        "value": value,
        "source": "api:vendor",
        "observed_at": date.today().isoformat(),
    }
    store = facade_for(tmp_path)
    return process_correction_record(
        record,
        {"schema_version": 1, "submitter": "svc", "defaults": {}},
        index=wiki_index(tmp_path / "wiki", reader=content_reader),
        store=store,
        registry_entities=load_target_registry(store),
        config=CFG,
    )


@pytest.mark.parametrize("first", ["name", "title"])
def test_a_name_replaces_the_handle_a_create_seeded_it_with(
    tmp_path: Path, content_reader: Any, first: str
) -> None:
    (tmp_path / "wiki").mkdir()
    cfg_fields = CFG["librarian"]["corrections"]["fields"]
    cfg_fields["title"] = {"shape": "scalar", "writers": ["svc"]}
    if first == "title":
        assert _send(tmp_path, content_reader, "title", "Makers").disposition == "applied"

    result = _send(tmp_path, content_reader, "name", "Zebra Works")

    [page] = (tmp_path / "wiki").glob("*.md")
    assert result.disposition == "applied"
    assert _name(page) == "Zebra Works"


def test_a_name_someone_gave_is_still_weighed(tmp_path: Path, content_reader: Any) -> None:
    (tmp_path / "wiki").mkdir()
    assert _send(tmp_path, content_reader, "name", "Zebra Works").disposition == "applied"

    result = _send(tmp_path, content_reader, "name", "Yak Works")

    [page] = (tmp_path / "wiki").glob("*.md")
    assert _name(page) in ("Zebra Works", "Yak Works")
    assert "own handle" not in result.reason


def _named_by_a_person(wiki: Path, key: str, page_source: str, handle_source: str) -> Path:
    """A page whose name equals its handle, but a person had a hand in it."""
    listed = key in ("domains", "slack_user_ids")
    held = f"{key}: [acme.test]" if listed else f"{key}: acme.test"
    attributed = (
        f"  {key}:\n  - value: acme.test\n    source: {handle_source}\n"
        if listed
        else f"  {key}: {handle_source}\n"
    )
    path = wiki / "c0ffee0000000009-acme.md"
    path.write_text(
        f"---\nuid: c0ffee0000000009\ntype: company\nname: acme.test\nsource: {page_source}\n"
        f"{held}\nfield_sources:\n{attributed}---\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    ("key", "page_source", "handle_source"),
    [
        ("domains", "user:me", "api:vendor"),
        ("domains", "{type: user, ref: me}", "api:vendor"),
        ("slack_user_ids", "user:me", "user:me"),
        ("domains", "api:vendor", "user:me"),
        ("domains", "api:other", "api:vendor"),
    ],
)
def test_a_name_a_person_may_have_given_is_not_a_placeholder(
    tmp_path: Path, content_reader: Any, key: str, page_source: str, handle_source: str
) -> None:
    (tmp_path / "wiki").mkdir()
    page = _named_by_a_person(tmp_path / "wiki", key, page_source, handle_source)
    store = facade_for(tmp_path)
    record = {
        "record": "correction",
        "target": {"handle": {key: "acme.test"}, "type": "company"},
        "op": "set",
        "field": "name",
        "value": "Guessed Works",
        "source": "claude:guess",
        "observed_at": date.today().isoformat(),
    }

    result = process_correction_record(
        record,
        {"schema_version": 1, "submitter": "svc", "defaults": {}},
        index=wiki_index(tmp_path / "wiki", reader=content_reader),
        store=store,
        registry_entities=load_target_registry(store),
        config=CFG,
    )

    assert "own handle" not in result.reason
    assert _name(page) == "acme.test"


@pytest.mark.parametrize("value", ["", "   ", None, 5])
def test_a_name_that_is_not_text_is_refused_for_that_record_only(
    tmp_path: Path, content_reader: Any, value: Any
) -> None:
    (tmp_path / "wiki").mkdir()
    page = _company(tmp_path / "wiki", IDS[0])
    before = page.read_bytes()

    result = _send(tmp_path, content_reader, "name", value)

    assert result.disposition == "raised-tier"
    assert page.read_bytes() == before


def test_a_person_ratifying_the_name_as_it_is_records_who_gave_it(tmp_path: Path) -> None:
    wiki = _seed(tmp_path, pages=2)
    page = _company(wiki, IDS[0])
    target = {"handle": {KEY: IDS[0]}, "type": "company"}
    _pending(wiki, [_block(1, target, field="name", value=IDS[0])])

    _run(tmp_path, CFG)

    meta, _ = parse_frontmatter(page.read_text(encoding="utf-8"))
    assert meta["field_sources"]["name"].startswith("user:")


def _counted_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    real, seen = corrections_registry.build_registry, [0]

    def counted(store: Any, **kwargs: Any) -> Any:
        seen[0] += 1
        return real(store, **kwargs)

    monkeypatch.setattr(corrections_registry, "build_registry", counted)
    return seen


def test_one_pass_reads_the_pages_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wiki = _seed(tmp_path, pages=2)
    blocks = [
        _block(n, {"handle": {KEY: ident}, "type": "company"}, field="name", value="Z")
        for n, ident in enumerate([IDS[0], IDS[1], "a" * 24])
    ]
    _pending(wiki, blocks)
    reads = _counted_reads(monkeypatch)

    report = _run(tmp_path, CFG)

    assert (report.held, reads[0]) == (3, 1)


def test_two_live_pages_stay_ambiguous_though_the_registry_lists_one(tmp_path: Path) -> None:
    wiki = _seed(tmp_path, pages=2)
    one = _company(wiki, IDS[0])
    _company(wiki, IDS[0], uid="c0ffee0000000002")
    entry = {"type": "company", "name": IDS[0], "handles": {KEY: IDS[0]}}
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"c0ffee0000000001": entry}}), encoding="utf-8"
    )
    _held_name(wiki, IDS[0])

    report = _run(tmp_path, CFG)

    assert (report.held, _name(one)) == (1, IDS[0])


@pytest.mark.parametrize("stale", ["the page is gone", "it lost the handle", "it changed type"])
def test_a_stale_registry_entry_does_not_win(tmp_path: Path, stale: str) -> None:
    wiki = _seed(tmp_path, pages=2)
    entry = {"type": "company", "name": "Old", "handles": {KEY: IDS[0]}}
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"c0ffee0000000002": entry}}), encoding="utf-8"
    )
    if stale != "the page is gone":
        old = _company(wiki, "old", uid="c0ffee0000000002")
        if stale == "it changed type":
            text = old.read_text(encoding="utf-8").replace("type: company", "type: person")
            old.write_text(text.replace(f"{KEY}: 'old'", f"{KEY}: '{IDS[0]}'"), "utf-8")
    page = _company(wiki, IDS[0])
    _held_name(wiki, IDS[0])

    report = _run(tmp_path, CFG)

    assert report.corrections_applied == 1
    assert _name(page) == "Zebra Works"


def test_spaces_around_a_handle_do_not_hide_the_page(tmp_path: Path) -> None:
    wiki = _seed(tmp_path, pages=2)
    page = _company(wiki, IDS[0])
    target = {"handle": {KEY: f"  {IDS[0]} "}, "type": "company"}
    _pending(wiki, [_block(1, target, field="name", value="Zebra Works")])

    _run(tmp_path, CFG)

    assert _name(page) == "Zebra Works"


def test_a_handle_added_in_the_run_is_found_later_in_it(
    tmp_path: Path, content_reader: Any
) -> None:
    (tmp_path / "wiki").mkdir()
    store = facade_for(tmp_path)
    registry = load_target_registry(store)
    index = wiki_index(tmp_path / "wiki", reader=content_reader)
    config: dict[str, Any] = {
        "librarian": {
            "corrections": {
                "fields": {
                    "domains": {"shape": "list", "writers": ["svc"]},
                    "industry": {"shape": "scalar", "writers": ["svc"]},
                }
            }
        }
    }

    def send(handle: dict[str, str], field: str, op: str, value: str) -> str:
        record = {
            "record": "correction",
            "target": {"handle": handle, "type": "company"},
            "op": op,
            "field": field,
            "value": value,
            "source": "api:vendor",
            "observed_at": date.today().isoformat(),
        }
        return process_correction_record(
            record,
            {"schema_version": 1, "submitter": "svc", "defaults": {}},
            index=index,
            store=store,
            registry_entities=registry,
            config=config,
        ).disposition

    send({KEY: IDS[0]}, "industry", "set", "Makers")
    send({KEY: IDS[0]}, "domains", "add", "zebra.test")
    send({"domains": "zebra.test"}, "industry", "set", "Makers")

    assert len(list((tmp_path / "wiki").glob("*.md"))) == 1


def test_a_registry_entry_for_a_page_that_lost_its_only_handle_is_ignored(
    tmp_path: Path,
) -> None:
    wiki = _seed(tmp_path, pages=2)
    entry = {"type": "company", "name": "Old", "handles": {KEY: IDS[0]}}
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"c0ffee0000000002": entry}}), encoding="utf-8"
    )
    old = _company(wiki, "old", uid="c0ffee0000000002")
    text = old.read_text(encoding="utf-8").replace(f"{KEY}: 'old'\n", "")
    old.write_text(text.replace(f"  {KEY}: api:vendor\n", ""), encoding="utf-8")
    before = old.read_bytes()
    _held_name(wiki, IDS[0])

    report = _run(tmp_path, CFG)

    assert (report.held, report.corrections_applied) == (1, 0)
    assert old.read_bytes() == before


def test_a_name_with_its_own_source_is_weighed(tmp_path: Path, content_reader: Any) -> None:
    (tmp_path / "wiki").mkdir()
    page = _company(tmp_path / "wiki", IDS[0])
    text = page.read_text(encoding="utf-8")
    page.write_text(
        text.replace("field_sources:\n", "field_sources:\n  name: api:vendor\n"), encoding="utf-8"
    )

    result = _send(tmp_path, content_reader, "name", "Zebra Works")

    assert "own handle" not in result.reason


def test_a_tick_leaves_a_held_block_to_the_daily_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, cache = tmp_path / "knowledge", tmp_path / "cache"
    wiki = _seed(root, pages=2)
    (root / "athenaeum.yaml").write_text(json.dumps(CFG), encoding="utf-8")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    pending = _held_name(wiki, IDS[0])
    reads = _counted_reads(monkeypatch)

    def tick() -> int:
        before = reads[0]
        main(["ingest", "--path", str(root), "--if-triggered"])
        capsys.readouterr()
        return reads[0] - before

    first = tick()
    quiet = tick()
    # A new answer of another kind brings a pass, which leaves the held block alone.
    other = _block(2, {"uid": "p1"}, answer="reject")
    pending.write_text(pending.read_text(encoding="utf-8") + "\n---\n\n" + other, "utf-8")
    with_new_answer = tick()
    stamp = cache / "answer-pass-stamp.json"
    data = json.loads(stamp.read_text(encoding="utf-8"))
    data.pop("digest", None)
    # A record an earlier build left behind changes nothing.
    data.update(at="2000-01-01T00:00:00Z", parked={"wiki": "x", "blocks": data["blocks"]})
    stamp.write_text(json.dumps(data), encoding="utf-8")
    daily = tick()

    assert (first, quiet, with_new_answer, daily) == (1, 0, 0, 1)


@pytest.mark.parametrize("key", ["apollo_organization_id", "alt_emails"])
def test_a_read_only_lookup_answers_from_the_registry_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    """Recall and ``resolve-handles`` read no page to answer a handle."""
    _seed(tmp_path, pages=2)
    entry = {"type": "person", "name": "P", "handles": {key: "Kept.Off@example.com"}}
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"p1": entry}}), encoding="utf-8"
    )
    reads = _counted_reads(monkeypatch)
    registry = corrections_registry.load_registry(facade_for(tmp_path))

    found = corrections_registry.handle_matches(registry, key, "Kept.Off@example.com")
    missed = corrections_registry.handle_matches(registry, key, "kept.off@example.com")

    assert (found, missed, reads[0]) == (["p1"], [], 0)


def test_an_address_listed_only_in_the_registry_still_resolves_a_correction(
    tmp_path: Path, content_reader: Any
) -> None:
    _seed(tmp_path, pages=2)
    entry = {"type": "person", "name": "P", "handles": {"alt_emails": ["kept@x.test"]}}
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"p1": entry}}), encoding="utf-8"
    )
    store = facade_for(tmp_path)

    found = corrections.resolve_target(
        {"type": "person", "handle": {"alt_emails": "kept@x.test"}},
        index=wiki_index(tmp_path / "wiki", reader=content_reader),
        registry_entities=corrections_registry.load_target_registry(store),
        store=store,
    )

    assert found is not None and found.name == "p1-person-1.md"


def _unlisted_target(tmp_path: Path) -> Path:
    """A page ``registry.json`` does not list, and a queued batch naming it."""
    wiki = _seed(tmp_path, pages=2)
    page = _company(wiki, IDS[0])
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {}}), encoding="utf-8"
    )
    raw = tmp_path / "raw" / "svc"
    raw.mkdir(parents=True)
    (raw / "20260806T030000Z-1a2b3c4d.jsonl").write_text(
        _batch(
            {
                "record": "correction",
                "target": {"handle": {KEY: IDS[0]}, "type": "company"},
                "op": "set",
                "field": "name",
                "value": "Zebra Works",
                "source": "api:vendor",
                "observed_at": date.today().isoformat(),
            },
            submitter="svc",
        ),
        encoding="utf-8",
    )
    return page


def test_the_correction_phase_reaches_a_page_the_registry_does_not_list(
    tmp_path: Path,
) -> None:
    page = _unlisted_target(tmp_path)
    pages = sorted((tmp_path / "wiki").glob("*.md"))

    _run_correction_phase(_make_ctx(tmp_path, CFG))

    assert _name(page) == "Zebra Works"
    assert sorted((tmp_path / "wiki").glob("*.md")) == pages


def test_the_dry_pass_plans_the_page_the_registry_does_not_list(
    tmp_path: Path,
) -> None:
    page = _unlisted_target(tmp_path)

    [outcome] = corrections._dry_pass(store=facade_for(tmp_path), config=CFG)

    [result] = outcome.results
    assert (result.disposition, result.entity_path) == ("applied", page)
    assert _name(page) == IDS[0]
