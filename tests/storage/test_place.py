"""The generic placement entry points: ask the table, get a place the store issued."""

from __future__ import annotations

import ast
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from athenaeum import pii
from athenaeum.config_core import StorageConfigError
from athenaeum.storage import (
    Destination,
    DiscardedPlacement,
    PlacementConflictError,
    append_ledger,
    is_issued,
    location_destination,
    move_record,
    put_record,
    record_destination,
    remove_record,
    route_for,
    value_class_destination,
)
from athenaeum.storage import (
    field_destination as _field_destination,
)
from tests.store_support import unopened_store as _at

#: The page-type lookup a records-tier caller hands the store.
field_destination = partial(_field_destination, entity_page_type=pii.entity_page_type)

OFF = {"embedded": False, "recallable": False, "merge_eligible": False}
CONTACT_FIELDS = ("emails", "phones", "former_emails", "alt_emails")


def _vault(root: str, *, sensitive: bool = True) -> dict[str, Any]:
    return {
        "backing_store": "markdown",
        "surface_root": root,
        "corpus_policy": OFF,
        "sensitive": sensitive,
    }


def _cfg(routes: Any = None, *, mapping: dict[str, str] | None = None) -> dict[str, Any]:
    storage: dict[str, Any] = {
        "adapters": {
            "vault": _vault("vault"),
            "vault2": _vault("vault2"),
            "archive": _vault("archive", sensitive=False),
        }
    }
    if mapping is not None:
        storage["mapping"] = mapping
    if routes is not None:
        storage["routes"] = routes
    return {"storage": storage}


def _operator_config() -> dict[str, Any]:
    return _cfg(
        [{"page_type": "person", "fields": list(CONTACT_FIELDS), "to": ["excluded"]}],
        mapping={"pii": "excluded"},
    )


def _page(root: Path, uid: str, page_type: str) -> None:
    wiki = root / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)
    (wiki / f"{page_type}-{uid}.md").write_text(
        f"---\nuid: {uid}\ntype: {page_type}\nname: {page_type} {uid}\n---\nBody.\n",
        encoding="utf-8",
    )


def _where(dest: Destination | None, root: Path) -> str | None:
    return None if dest is None else dest.location


# --- the resolution order, asked through a uid ------------------------------


def test_field_destination_follows_resolution_order(tmp_path: Path) -> None:
    cfg = _cfg(
        [
            {"page_type": "person", "fields": ["emails"], "to": ["vault"]},
            {"page_type": "*", "fields": ["badge", "emails"], "to": ["vault2"]},
        ],
        mapping={"company": "archive"},
    )
    for uid, page_type in (("p1", "person"), ("c1", "company"), ("k1", "concept")):
        _page(tmp_path, uid, page_type)
    # The rule for the field of that page type wins over the rule on every page type.
    assert _where(
        field_destination(_at(tmp_path), cfg, uid="p1", field="emails"), tmp_path
    ) == "vault"
    # The rule on every page type wins over the whole-type rule of the page's type.
    assert _where(
        field_destination(_at(tmp_path), cfg, uid="c1", field="badge"), tmp_path
    ) == "vault2"
    assert _where(
        field_destination(_at(tmp_path), cfg, uid="k1", field="emails"), tmp_path
    ) == "vault2"
    # The whole-type rule places a field no field rule names.
    assert (
        _where(
        field_destination(_at(tmp_path), cfg, uid="c1", field="nickname"), tmp_path
    ) == "archive"
    )
    # A destination carries the location's directory.
    dest = field_destination(_at(tmp_path), cfg, uid="p1", field="emails")
    assert dest is not None and dest.root == tmp_path / "vault"


def test_orphan_uid_matches_the_wildcard(tmp_path: Path) -> None:
    cfg = _cfg(
        [
            {"page_type": "person", "fields": ["emails"], "to": ["vault"]},
            {"page_type": "*", "fields": ["badge"], "to": ["vault2"]},
        ]
    )
    # No page carries this uid: only the rule on every page type can apply.
    assert (
        _where(
        field_destination(_at(tmp_path), cfg, uid="nobody", field="badge"), tmp_path
    ) == "vault2"
    )
    assert field_destination(_at(tmp_path), cfg, uid="nobody", field="emails") is None


def test_unrouted_field_stays_on_the_page(tmp_path: Path) -> None:
    cfg = _cfg([{"page_type": "person", "fields": ["emails"], "to": ["vault"]}])
    _page(tmp_path, "p1", "person")
    _page(tmp_path, "c1", "company")
    assert field_destination(_at(tmp_path), cfg, uid="p1", field="nickname") is None
    assert field_destination(_at(tmp_path), cfg, uid="c1", field="emails") is None
    assert field_destination(_at(tmp_path), _cfg(), uid="p1", field="emails") is None


def test_default_rule_places_a_written_value_for_every_page_type(tmp_path: Path) -> None:
    cfg = _operator_config()
    types = ("person", "company", "concept", "tool", "project", "reference", "principle", "source")
    for i, page_type in enumerate(types):
        _page(tmp_path, f"u{i}", page_type)
    for i, _ in enumerate(types):
        for name in CONTACT_FIELDS:
            dest = field_destination(_at(tmp_path), cfg, uid=f"u{i}", field=name)
            assert dest is not None and dest.location == "excluded", (i, name)
            assert dest.root == tmp_path / "excluded"
    # A uid with no page lands there too, and a field no rule names stays on the page.
    assert _where(
        field_destination(_at(tmp_path), cfg, uid="x", field="emails"), tmp_path
    ) == "excluded"
    assert field_destination(_at(tmp_path), cfg, uid="u1", field="nickname") is None
    # The company's own frontmatter is not moved by the rule for written values.
    assert route_for("company", "emails", config=cfg).targets == ()


def test_discarded_field_has_no_destination(tmp_path: Path) -> None:
    cfg = _cfg([{"page_type": "person", "fields": ["salary"], "to": []}])
    _page(tmp_path, "p1", "person")
    with pytest.raises(DiscardedPlacement):
        field_destination(_at(tmp_path), cfg, uid="p1", field="salary")


# --- the other two questions ------------------------------------------------


def test_record_destination_asks_the_table(tmp_path: Path) -> None:
    cfg = _cfg(mapping={"recipe": "archive"})
    dest = record_destination(_at(tmp_path), cfg, page_type="recipe")
    assert (dest.location, dest.root) == ("archive", tmp_path / "archive")
    other = record_destination(_at(tmp_path), cfg, page_type="company")
    assert other.location == "wiki-markdown-embedded"
    assert other.root == tmp_path / "wiki"


def test_location_destination_issues_the_named_location_and_refuses_an_unknown_one(
    tmp_path: Path,
) -> None:
    cfg = _cfg()
    dest = location_destination(_at(tmp_path), cfg, location="vault2")
    assert is_issued(dest)
    assert (dest.location, dest.root) == ("vault2", tmp_path / "vault2")
    # It asks no rule: a location no route names still answers.
    assert location_destination(_at(tmp_path), cfg, location="archive").root == tmp_path / "archive"
    with pytest.raises(StorageConfigError, match="unknown storage location 'nosuch'"):
        location_destination(_at(tmp_path), cfg, location="nosuch")


def test_value_class_destination_is_the_class_vault_or_none(tmp_path: Path) -> None:
    cfg = _cfg(mapping={"secret": "vault"})
    dest = value_class_destination(_at(tmp_path), cfg, value_class="secret")
    assert dest is not None
    assert (dest.location, dest.root) == ("vault", tmp_path / "vault" / "sensitivity" / "secret")
    assert value_class_destination(_at(tmp_path), cfg, value_class="other") is None


def test_value_class_rule_that_discards_has_no_destination(tmp_path: Path) -> None:
    cfg = _cfg([{"sensitivity_class": "secret", "to": []}])
    with pytest.raises(DiscardedPlacement):
        value_class_destination(_at(tmp_path), cfg, value_class="secret")


def test_every_question_refuses_a_conflict(tmp_path: Path) -> None:
    cfg = _cfg(
        [{"page_type": "*", "fields": ["emails"], "to": ["vault2"]}], mapping={"pii": "vault"}
    )
    _page(tmp_path, "p1", "person")
    with pytest.raises(PlacementConflictError):
        field_destination(_at(tmp_path), cfg, uid="p1", field="emails")
    with pytest.raises(PlacementConflictError):
        record_destination(_at(tmp_path), cfg, page_type="pii")
    with pytest.raises(PlacementConflictError):
        value_class_destination(_at(tmp_path), cfg, value_class="pii")


def test_a_destination_cannot_be_made_outside_the_store(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        Destination("vault", tmp_path)
    with pytest.raises(TypeError):
        put_record(tmp_path, "x.md", "text")  # type: ignore[arg-type]


# --- the write helpers ------------------------------------------------------


def test_write_helpers_put_move_remove_and_append(tmp_path: Path) -> None:
    dest = record_destination(
        _at(tmp_path), _cfg(mapping={"recipe": "archive"}), page_type="recipe"
    )
    put_record(dest, "a.md", "one\n")
    assert (tmp_path / "archive" / "a.md").read_text() == "one\n"
    move_record(dest, "a.md", "b.md")
    assert not (tmp_path / "archive" / "a.md").exists()
    assert (tmp_path / "archive" / "b.md").read_text() == "one\n"
    append_ledger(dest, "log.jsonl", '{"n": 1}\n')
    append_ledger(dest, "log.jsonl", '{"n": 2}\n')
    assert (tmp_path / "archive" / "log.jsonl").read_text() == '{"n": 1}\n{"n": 2}\n'
    assert remove_record(dest, "b.md") is True
    assert remove_record(dest, "b.md") is False


# --- the pii writers take what a store issued -------------------------------

_AT = "2026-12-15T10:00:00Z"


def _seed(root: Path) -> Path:
    write = pii.record_contact_value(
        root,
        "seed@example.org",
        uid="uid-seed",
        usage_class=pii.USAGE_CLASS_OBSERVED,
        source="raw/seed.md",
        observed_at=_AT,
    )
    return write.path


_WRITERS: dict[str, Any] = {
    "append_observation": lambda r: pii.append_observation(
        r,
        obs_id="o1",
        identifier="a@example.org",
        person_id="uid-a",
        observed_at=_AT,
        source_msg_id="m1",
    ),
    "append_supersession": lambda r: pii.append_supersession(
        r, retracts="o1", reason="wrong", at=_AT
    ),
    "record_observed_contact_value": lambda r: pii.record_observed_contact_value(
        r, "b@example.org", uid="uid-b", source="raw/b.md", observed_at=_AT
    ),
    "record_contact_value": lambda r: pii.record_contact_value(
        r,
        "c@example.org",
        uid="uid-c",
        usage_class=pii.USAGE_CLASS_OBSERVED,
        source="raw/c.md",
        observed_at=_AT,
    ),
    "place_contact_value": lambda r: pii.place_contact_value(
        r,
        "d@example.org",
        verdict="own",
        target_uid="uid-d",
        target_name="D",
        original_source="raw/d.md",
        observed_at=_AT,
        apply=True,
    ),
    "mark_bounced": lambda r: pii.mark_bounced(
        r, "e@example.org", diagnostic="550", observed_at=_AT, source="raw/e.md"
    ),
    "fold_orphaned_bounce_marks": lambda r: pii.fold_orphaned_bounce_marks(r),
    "retire_contact_record": lambda r: pii.retire_contact_record(
        r,
        _seed(r.root if isinstance(r, Destination) else r),
        folded_into=None,
        reason="test",
        at=_AT,
    ),
}


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


@pytest.mark.parametrize("writer", sorted(_WRITERS))
def test_writers_accept_a_destination(writer: str, tmp_path: Path) -> None:
    """A destination from the store writes exactly what the same directory as a path does."""
    cfg = _operator_config()
    via_path = tmp_path / "by-path"
    via_dest = tmp_path / "by-destination"
    via_path.mkdir()
    via_dest.mkdir()
    dest = record_destination(_at(via_dest), cfg, page_type="pii")
    assert dest.root == via_dest / "excluded"
    dest.root.mkdir(parents=True)
    path_root = via_path / "excluded"
    path_root.mkdir()
    _WRITERS[writer](path_root)
    _WRITERS[writer](dest)
    assert _tree(dest.root) == _tree(path_root)


def test_the_writers_are_all_the_ones_the_split_names() -> None:
    assert len(_WRITERS) == 8


# --- the root resolvers are wrappers over the table -------------------------


def test_contacts_surface_root_is_a_wrapper_over_the_table(
    tmp_path: Path, open_test_store
) -> None:
    for cfg, expected in (
        (_operator_config(), "excluded"),
        (_cfg(mapping={"pii": "vault"}), "vault"),
        (_cfg(), "wiki"),
    ):
        root = pii.contacts_surface_root(open_test_store(tmp_path), cfg)
        assert root == record_destination(_at(tmp_path), cfg, page_type=pii.PII_ENTITY_CLASS).root
        assert root == tmp_path / expected
        assert pii.excluded_surface_root(
            pii.PII_ENTITY_CLASS, open_test_store(tmp_path), cfg
        ) == root


def test_the_resolver_follows_the_table_not_the_mapping_alone(
    tmp_path: Path, open_test_store
) -> None:
    # A whole-type route is a record entry of the table; the resolver reads it from there.
    cfg = _cfg([{"page_type": "recipe", "to": ["vault"]}])
    assert record_destination(_at(tmp_path), cfg, page_type="recipe").location == "vault"
    assert pii.excluded_surface_root("recipe", open_test_store(tmp_path), cfg) == tmp_path / "vault"


def test_place_module_takes_no_contact_name() -> None:
    source = Path(__file__).parents[2] / "src/athenaeum/storage/place.py"
    names = {
        node.id for node in ast.walk(ast.parse(source.read_text())) if isinstance(node, ast.Name)
    }
    assert not {n for n in names if "contact" in n.lower() or n in {"emails", "phones"}}


# --- a Destination cannot be forged -----------------------------------------


def _issued(tmp_path: Path) -> Destination:
    return record_destination(
        _at(tmp_path), _cfg(mapping={"recipe": "archive"}), page_type="recipe"
    )


def test_replace_cannot_make_a_destination(tmp_path: Path) -> None:
    import copy
    import dataclasses
    import pickle

    dest = _issued(tmp_path)
    with pytest.raises(TypeError):
        dataclasses.replace(dest, root=Path("/elsewhere"))  # type: ignore[type-var]
    with pytest.raises(TypeError):
        copy.copy(dest)
    with pytest.raises(TypeError):
        copy.deepcopy(dest)
    with pytest.raises(TypeError):
        pickle.dumps(dest)
    with pytest.raises(AttributeError):
        dest.root = Path("/elsewhere")  # type: ignore[misc]


def test_a_hand_built_destination_is_refused_everywhere(tmp_path: Path) -> None:
    forged = object.__new__(Destination)
    object.__setattr__(forged, "location", "archive")
    object.__setattr__(forged, "root", tmp_path / "elsewhere")
    with pytest.raises(TypeError):
        Destination("archive", tmp_path / "elsewhere", object())
    for write in (
        lambda: put_record(forged, "x.md", "text"),
        lambda: remove_record(forged, "x.md"),
        lambda: append_ledger(forged, "x.jsonl", "{}\n"),
        lambda: move_record(forged, "a", "b"),
        lambda: pii.append_supersession(forged, retracts="o", reason="r", at=_AT),
        lambda: pii.mark_bounced(
            forged, "e@example.org", diagnostic="550", observed_at=_AT, source="s"
        ),
    ):
        with pytest.raises(TypeError):
            write()
    assert not (tmp_path / "elsewhere").exists()


def test_field_destination_page_type_hint_applies_only_without_a_page(tmp_path: Path) -> None:
    cfg = _cfg([{"page_type": "person", "fields": ["emails"], "to": ["vault"]}])
    # No page for the uid: the caller's page type picks the rule.
    dest = field_destination(_at(tmp_path), cfg, uid="ghost", field="emails", page_type="person")
    assert dest is not None and dest.location == "vault"
    assert field_destination(_at(tmp_path), cfg, uid="ghost", field="emails") is None
    # A page of another type wins over the hint.
    _page(tmp_path, "k1", "concept")
    assert field_destination(
        _at(tmp_path), cfg, uid="k1", field="emails", page_type="person"
    ) is None
    # A discard rule applies by the hint too.
    gone = _cfg([{"page_type": "person", "fields": ["emails"], "to": []}])
    with pytest.raises(DiscardedPlacement):
        field_destination(_at(tmp_path), gone, uid="ghost", field="emails", page_type="person")
