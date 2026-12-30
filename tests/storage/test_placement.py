"""The placement table: one destination per key, one resolution order (athenaeum#3526)."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from athenaeum import pii, storage_settings
from athenaeum.storage import (
    PlacementConflictError,
    StorageConfigError,
    compile_placement,
    configured_routes,
    facade_for,
    placement_for,
    resolve_adapter_for_class,
    route_for,
    route_for_sensitivity_class,
    routed_storage_mapping,
    surface_root_for_class,
    target_root,
)
from athenaeum.storage_settings import CONTACT_DETAILS_PROTECT_RULE

OFF = {"embedded": False, "recallable": False, "merge_eligible": False}
CONTACT_FIELDS = ("emails", "phones", "former_emails", "alt_emails")
#: Every page type of a deployment with records in several types, and a uid with no page.
TYPE_MIX = ("person", "company", "concept", "tool", "project", "reference", "principle", "source")


def _adapters() -> dict[str, Any]:
    def vault(root: str, *, sensitive: bool = True) -> dict[str, Any]:
        return {
            "backing_store": "markdown",
            "surface_root": root,
            "corpus_policy": OFF,
            "sensitive": sensitive,
        }

    return {
        "vault": vault("vault"),
        "vault2": vault("vault2"),
        "archive": vault("archive", sensitive=False),
    }


def _cfg(
    routes: Any = None,
    *,
    mapping: dict[str, str] | None = None,
    protect: str | None = None,
    off_corpus: str | None = None,
) -> dict[str, Any]:
    storage: dict[str, Any] = {"adapters": _adapters()}
    if mapping is not None:
        storage["mapping"] = mapping
    if routes is not None:
        storage["routes"] = routes
    cfg: dict[str, Any] = {"storage": storage}
    if protect is not None:
        cfg["access"] = {"version": 2, "contact_details": {"protect": protect}}
    if off_corpus is not None:
        cfg["off_corpus"] = {"enabled": True, "adapter": off_corpus}
    return cfg


def _operator_config(*, protect: str | None = None) -> dict[str, Any]:
    """The shape of a deployment that keeps contact data out: a mapping, one type's field rule."""
    return _cfg(
        [{"page_type": "person", "fields": list(CONTACT_FIELDS), "to": ["excluded"]}],
        mapping={"pii": "excluded"},
        protect=protect,
    )


# --- the shorthands compile into the table ---------------------------------


@pytest.mark.parametrize(
    ("cfg", "ask", "location", "rule", "origin"),
    [
        pytest.param(
            _cfg(mapping={"recipe": "archive"}),
            {"page_type": "recipe"},
            "archive",
            "storage.mapping.recipe",
            "record",
            id="mapping-type",
        ),
        pytest.param(
            _cfg(mapping={"secret": "archive"}),
            {"value_class": "secret"},
            "archive",
            "storage.mapping.secret",
            "value_class",
            id="mapping-value-class",
        ),
        pytest.param(
            _cfg(mapping={"pii": "excluded"}),
            {"page_type": "company", "field": "emails"},
            "excluded",
            "storage.mapping.pii",
            "all-types field",
            id="mapping-pii-default-rule",
        ),
        pytest.param(
            _cfg(protect="vault"),
            {"value_class": "pii"},
            "vault",
            CONTACT_DETAILS_PROTECT_RULE,
            "value_class",
            id="contact_details",
        ),
        pytest.param(
            _cfg(off_corpus="archive"),
            {"erasure": True},
            "archive",
            "off_corpus.adapter",
            "erasure",
            id="off_corpus",
        ),
        pytest.param(
            _cfg([{"sensitivity_class": "secret", "to": "vault"}]),
            {"value_class": "secret"},
            "vault",
            "storage.routes[0]",
            "value_class",
            id="route-value-class",
        ),
        pytest.param(
            _cfg([{"page_type": "hr", "to": "archive"}]),
            {"page_type": "hr", "field": "salary"},
            "archive",
            "storage.routes[0]",
            "record",
            id="route-whole-type-places-its-fields",
        ),
    ],
)
def test_shorthands_compile(
    cfg: dict[str, Any], ask: dict[str, Any], location: str, rule: str, origin: str
) -> None:
    placement = placement_for(cfg, **ask)
    assert (placement.location, placement.rule, placement.origin) == (location, rule, origin)


def test_a_discard_rule_is_a_placement_with_no_location() -> None:
    cfg = _cfg([{"page_type": "person", "fields": ["salary"], "to": []}])
    placement = placement_for(cfg, page_type="person", field="salary")
    assert placement.discarded and placement.location is None
    assert placement.rule == "storage.routes[0]"


def test_nothing_places_it_so_it_stays_on_the_page() -> None:
    placement = placement_for(_cfg(), page_type="person", field="nickname")
    assert placement.stays_on_page and placement.location is None and placement.rule is None
    assert compile_placement({}).entries == ()


# --- resolution order -------------------------------------------------------


def test_field_rule_overrides_page_type_rule_for_that_field() -> None:
    cfg = _cfg(
        [
            {"page_type": "person", "to": "archive"},
            {"page_type": "person", "fields": ["salary"], "to": "vault"},
        ]
    )
    assert placement_for(cfg, page_type="person", field="salary").location == "vault"
    assert placement_for(cfg, page_type="person", field="nickname").location == "archive"
    assert placement_for(cfg, page_type="person").location == "archive"


def test_type_field_rule_beats_wildcard_beats_whole_type() -> None:
    cfg = _cfg(
        [
            {"page_type": "company", "to": "archive"},
            {"page_type": "company", "fields": ["salary"], "to": "vault"},
            {"page_type": "*", "fields": ["salary", "badge"], "to": "vault2"},
        ]
    )
    where = {
        (page, field): placement_for(cfg, page_type=page, field=field).location
        for page, field in [
            ("company", "salary"),
            ("person", "salary"),
            ("company", "badge"),
            ("company", "nickname"),
            ("person", "nickname"),
            (None, "salary"),
            (None, "nickname"),
        ]
    }
    assert where == {
        ("company", "salary"): "vault",
        ("person", "salary"): "vault2",
        ("company", "badge"): "vault2",
        ("company", "nickname"): "archive",
        ("person", "nickname"): None,
        (None, "salary"): "vault2",
        (None, "nickname"): None,
    }


def test_a_rule_for_every_page_type_must_name_fields() -> None:
    with pytest.raises(StorageConfigError, match="must name the fields"):
        compile_placement(_cfg([{"page_type": "*", "to": "vault"}]))


# --- two settings, one thing, two places ------------------------------------


@pytest.mark.parametrize(
    ("cfg", "settings", "locations"),
    [
        pytest.param(
            _cfg(
                [{"sensitivity_class": "secret", "to": "vault"}],
                mapping={"secret": "archive"},
            ),
            ("storage.mapping.secret", "storage.routes[0]"),
            ("'archive'", "'vault'"),
            id="mapping-vs-route-class",
        ),
        pytest.param(
            _cfg([{"sensitivity_class": "pii", "to": "archive"}], protect="vault"),
            ("storage.routes[0]", CONTACT_DETAILS_PROTECT_RULE),
            ("'archive'", "'vault'"),
            id="contact_details-vs-value-class",
        ),
        pytest.param(
            _cfg(mapping={"pii": "excluded"}, protect="vault"),
            ("storage.mapping.pii", CONTACT_DETAILS_PROTECT_RULE),
            ("'excluded'", "'vault'"),
            id="mapping-pii-vs-contact_details",
        ),
        pytest.param(
            _cfg(
                [{"page_type": "*", "fields": ["emails"], "to": "vault"}],
                mapping={"pii": "excluded"},
            ),
            ("storage.routes[0]", "storage.mapping.pii"),
            ("'vault'", "'excluded'"),
            id="two-wildcards",
        ),
        pytest.param(
            _cfg(
                [{"sensitivity_class": "secret", "to": []}],
                mapping={"secret": "archive"},
            ),
            ("storage.mapping.secret", "storage.routes[0]"),
            ("'archive'", "nowhere"),
            id="discard-vs-mapping",
        ),
    ],
)
def test_conflict_refused(
    cfg: dict[str, Any], settings: tuple[str, str], locations: tuple[str, str]
) -> None:
    with pytest.raises(PlacementConflictError) as caught:
        configured_routes(cfg)
    message = str(caught.value)
    for text in (*settings, *locations):
        assert text in message
    assert "Nothing was moved" in message


@pytest.mark.parametrize("id_", ["mapping-vs-route-class", "two-wildcards", "contact_details"])
def test_the_refusal_is_the_placement_error_and_names_nothing_moved(id_: str) -> None:
    cfgs = {
        "mapping-vs-route-class": _cfg(
            [{"sensitivity_class": "secret", "to": "vault"}], mapping={"secret": "archive"}
        ),
        "two-wildcards": _cfg(
            [{"page_type": "*", "fields": ["emails"], "to": "vault"}], mapping={"pii": "excluded"}
        ),
        "contact_details": _cfg(mapping={"pii": "excluded"}, protect="vault"),
    }
    with pytest.raises(PlacementConflictError, match="Nothing was moved"):
        configured_routes(cfgs[id_])
    with pytest.raises(PlacementConflictError):
        compile_placement(cfgs[id_])
    with pytest.raises(PlacementConflictError):
        route_for("person", "emails", config=cfgs[id_])


def test_two_rules_for_one_field_stay_refused() -> None:
    cfg = _cfg(
        [
            {"page_type": "*", "fields": ["badge"], "to": "vault"},
            {"page_type": "*", "fields": ["badge"], "to": "vault2"},
        ]
    )
    with pytest.raises(StorageConfigError, match="more than once"):
        configured_routes(cfg)


# --- a placement conflict fails closed in the readers that read the rules ----

# Every refusal shape, through the readers, for a typed and an untyped note.
_SHAPES = {
    "mapping-vs-route-class": _cfg(
        [{"sensitivity_class": "secret", "to": "vault"}], mapping={"secret": "archive"}
    ),
    "contact_details-vs-value-class": _cfg(
        [{"sensitivity_class": "pii", "to": "archive"}], protect="vault"
    ),
    "mapping-pii-vs-contact_details": _cfg(mapping={"pii": "vault2"}, protect="vault"),
    "two-wildcards": _cfg(
        [{"page_type": "*", "fields": ["emails"], "to": "vault"}], mapping={"pii": "vault2"}
    ),
    "discard-vs-mapping": _cfg(
        [{"sensitivity_class": "secret", "to": []}], mapping={"secret": "archive"}
    ),
}
_NOTES = {
    "typed": "---\ntype: person\nemails: [a@example.com]\n---\nbody\n",
    "untyped": "---\nname: Alex\n---\nreach me at a@example.com\n",
}


@pytest.mark.parametrize("note", sorted(_NOTES))
@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_every_refusal_shape_fails_closed_in_both_screens(
    shape: str, note: str, tmp_path: Path
) -> None:
    from athenaeum.models import RawFile
    from athenaeum.sensitivity_routing import SensitivityRoutingError
    from athenaeum.storage.value_routing import screen_note_for_intake, screen_raw_for_read
    from tests.reader_support import reader_over

    cfg = {**_SHAPES[shape], "sensitivity": {"routing": {"enabled": True}}}
    with pytest.raises(SensitivityRoutingError, match="Nothing was moved"):
        screen_note_for_intake(
            _NOTES[note], raw_ref="raw:x.md", config=cfg, knowledge_root=tmp_path
        )
    path = tmp_path / "x.md"
    path.write_text(_NOTES[note], encoding="utf-8")
    raw = RawFile(path=path, source="src", timestamp="", uuid8="", reader=reader_over(tmp_path))
    with pytest.raises(SensitivityRoutingError, match="Nothing was moved"):
        screen_raw_for_read(raw, config=cfg, knowledge_root=tmp_path)


@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_the_class_route_lookup_refuses_every_shape(shape: str) -> None:
    from athenaeum.storage import route_for_sensitivity_class

    for cls in ("pii", "secret"):
        with pytest.raises(PlacementConflictError):
            route_for_sensitivity_class(cls, _SHAPES[shape])


def test_remember_refuses_an_untyped_conflict_and_writes_nothing(tmp_path: Path) -> None:
    from athenaeum.init import init_knowledge_dir
    from athenaeum.remember import remember_write

    kb = init_knowledge_dir(tmp_path / "kb")
    cfg = {
        **_cfg(mapping={"pii": "vault2"}, protect="vault"),
        "sensitivity": {"routing": {"enabled": True}},
    }
    cfg["storage"]["adapters"] = {
        name: {**spec, "surface_root": str(tmp_path / name)}
        for name, spec in cfg["storage"]["adapters"].items()
    }
    before = sorted(p for p in tmp_path.rglob("*") if p.is_file())
    result = remember_write(
        facade_for(kb, cfg), _NOTES["untyped"], "sessions",
        sources="user-stated:test", config=cfg,
    )  # fmt: skip
    assert not result.startswith("Saved to") and "Nothing was moved" in result
    assert "a@example.com" not in result
    assert sorted(p for p in tmp_path.rglob("*") if p.is_file()) == before


_CONFLICT = _cfg(
    [
        {"page_type": "person", "fields": ["emails"], "to": "vault"},
        {"sensitivity_class": "secret", "to": "vault"},
    ],
    mapping={"secret": "archive"},
)
_NOTE = "---\ntype: person\nemails: [a@example.com]\n---\nbody\n"


def test_intake_screen_refuses_a_placement_conflict(tmp_path: Path) -> None:
    from athenaeum.sensitivity_routing import SensitivityRoutingError
    from athenaeum.storage.value_routing import screen_note_for_intake

    with pytest.raises(SensitivityRoutingError, match="Nothing was moved"):
        screen_note_for_intake(_NOTE, raw_ref="raw:x.md", config=_CONFLICT, knowledge_root=tmp_path)


def test_compile_read_screen_refuses_a_placement_conflict(tmp_path: Path) -> None:
    from athenaeum.models import RawFile
    from athenaeum.sensitivity_routing import SensitivityRoutingError
    from athenaeum.storage.value_routing import screen_raw_for_read
    from tests.reader_support import reader_over

    path = tmp_path / "x.md"
    path.write_text(_NOTE, encoding="utf-8")
    raw = RawFile(path=path, source="src", timestamp="", uuid8="", reader=reader_over(tmp_path))
    with pytest.raises(SensitivityRoutingError, match="Nothing was moved"):
        screen_raw_for_read(raw, config=_CONFLICT, knowledge_root=tmp_path)


def test_raw_screening_whole_page_types_holds_everything_on_a_placement_conflict() -> None:
    from athenaeum.raw_screening import whole_page_types

    assert whole_page_types(_CONFLICT) == frozenset({"*"})


def test_store_screen_whole_page_types_holds_everything_on_a_placement_conflict() -> None:
    from athenaeum.storage.screen import HOLD_ALL, whole_page_types

    assert whole_page_types(_CONFLICT) == frozenset({HOLD_ALL})


def test_the_same_destination_from_two_settings_is_not_a_conflict() -> None:
    cfg = _cfg(
        [{"sensitivity_class": "secret", "to": "archive"}],
        mapping={"secret": "archive", "pii": "vault"},
        protect="vault",
    )
    configured_routes(cfg)
    assert placement_for(cfg, value_class="pii").location == "vault"
    assert placement_for(cfg, value_class="secret").location == "archive"


def test_unrelated_keys_do_not_conflict() -> None:
    cfg = _cfg(
        [
            {"page_type": "person", "fields": ["emails"], "to": "vault"},
            {"sensitivity_class": "secret", "to": "archive"},
        ],
        mapping={"pii": "excluded", "recipe": "archive"},
    )
    # A field rule on a type beats the default rule on every type; they place different keys.
    assert placement_for(cfg, page_type="person", field="emails").location == "vault"
    assert placement_for(cfg, page_type="company", field="emails").location == "excluded"


# --- the live shape of config: nothing regresses ----------------------------


def test_default_rule_places_the_live_type_mix_where_it_is(tmp_path: Path) -> None:
    cfg = _operator_config()
    where_pii_goes = resolve_adapter_for_class("pii", cfg).name
    assert where_pii_goes == "excluded"
    for page_type in (*TYPE_MIX, None):
        for field in CONTACT_FIELDS:
            placement = placement_for(cfg, page_type=page_type, field=field)
            assert placement.location == where_pii_goes, (page_type, field)
            assert target_root(placement.location or "", cfg, tmp_path) == surface_root_for_class(
                "pii", cfg, tmp_path
            )
        # What is not a contact field stays on the page, whatever the type.
        assert placement_for(cfg, page_type=page_type, field="nickname").stays_on_page
    # A person's own fields: the table says what route_for says.
    for field in CONTACT_FIELDS:
        assert route_for("person", field, config=cfg).targets == ("excluded",)
        assert placement_for(cfg, page_type="person", field=field).rule == "storage.routes[0]"


def test_live_config_compiles_unchanged() -> None:
    for protect in (None, "excluded"):
        cfg = _operator_config(protect=protect)
        routes = configured_routes(cfg)
        assert [(r.page_type, r.fields, r.to, r.index) for r in routes] == [
            ("person", CONTACT_FIELDS, ("excluded",), 0)
        ]
        assert routed_storage_mapping(cfg) == {"pii": "excluded"}
        assert route_for("person", "emails", config=cfg).targets == ("excluded",)
        assert route_for("company", "emails", config=cfg).targets == ()
        assert route_for("person", "nickname", config=cfg).targets == ()
        assert resolve_adapter_for_class("pii", cfg).name == "excluded"
        assert placement_for(cfg, value_class="pii").location == "excluded"


def test_a_config_with_no_placement_setting_has_an_empty_table() -> None:
    assert compile_placement(_cfg()).entries == ()
    assert compile_placement(None).entries == ()


def test_a_malformed_contact_choice_is_not_reported_by_every_route_read() -> None:
    cfg = _cfg(mapping={"recipe": "archive"})
    cfg["access"] = {"version": 2, "contact_details": "banana"}
    assert placement_for(cfg, page_type="recipe").location == "archive"


# --- the contact names live in config, not in storage -----------------------


def test_no_contact_name_in_storage_policy() -> None:
    source = (Path(__file__).parents[2] / "src/athenaeum/storage/placement.py").read_text()
    assert not re.findall(r"pii|emails|phones", source, flags=re.IGNORECASE)


_CONTACT_NAME = re.compile(
    r"(?<![A-Za-z0-9])(pii|emails?|phones?|former_emails|alt_emails|contact_details|contacts?)"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)

#: String literals, per file, that name an artifact (a ledger's, an index's or a directory's
#: file name) or point at the module that owns one; never an identifier, never another file.
_NAME = r"[\w./{}-]+"
_ARTIFACT_LITERALS: dict[str, tuple[str, ...]] = {
    "allowed.py": (r"_pii-allowlist\.yml",),
    "backends/files.py": (r"_pii-allowlist\.ya?ml",),
    "local.py": (_NAME,),
    "registry.py": (_NAME, r"\w+\.py\b.*", r"storage\.local kind \w+"),
}

#: Text that is not a contact policy: the module that owns the field lists (named, never
#: imported, because it imports this package) and git's own configuration key.
_ALLOWED_TEXT = frozenset({"athenaeum.pii", "user.email"})


def _contact_names_in_code(
    path: Path, allowed_literals: tuple[str, ...] = ()
) -> list[tuple[int, str]]:
    """Each name and string in *path*'s code (no docstring, no comment) that is a contact name."""
    tree = ast.parse(path.read_text())
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        texts: list[str] = []
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings and not any(
                re.fullmatch(pattern, node.value, flags=re.DOTALL) for pattern in allowed_literals
            ):
                texts.append(node.value)
        elif isinstance(node, ast.Name):
            texts.append(node.id)
        elif isinstance(node, ast.Attribute):
            texts.append(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            texts.append(node.name)
        elif isinstance(node, ast.arg):
            texts.append(node.arg)
        elif isinstance(node, ast.alias):
            texts.append(node.name)
        found.extend(
            (getattr(node, "lineno", 0), text)
            for text in texts
            if text not in _ALLOWED_TEXT and _CONTACT_NAME.search(text)
        )
    return found


def test_no_contact_name_anywhere_in_storage() -> None:
    """Storage places by page type, field and class of value; it names no kind of information."""
    root = Path(__file__).parents[2] / "src/athenaeum/storage"
    hits = {
        str(path.relative_to(root)): names
        for path in sorted(root.rglob("*.py"))
        if (
            names := _contact_names_in_code(
                path, _ARTIFACT_LITERALS.get(str(path.relative_to(root)), ())
            )
        )
    }
    assert hits == {}


def test_the_scan_sees_a_contact_name(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text('"""Doc about emails."""\n\n\ndef f(emails):\n    return "pii"\n')
    assert sorted(text for _, text in _contact_names_in_code(planted)) == ["emails", "pii"]


def test_the_default_field_list_is_the_one_the_writers_use() -> None:
    assert storage_settings.DEFAULT_CONTACT_RULE_FIELDS == pii.BUILTIN_CONTACT_FIELDS
    assert set(pii.RECORDABLE_CONTACT_FIELDS) <= set(storage_settings.DEFAULT_CONTACT_RULE_FIELDS)


# --- every page type's contact values land where they do today --------------

_NON_PERSON_TYPES = ("company", "concept", "tool", "project", "reference", "principle", "source")
#: What ``route_for`` answers on the base this release was built from (develop at 7342ccaa),
#: for the shape of config the operator runs: ``(targets, rule, sensitive, discarded)``.
_PERSON_FIELD = (("excluded",), "storage.routes.person", True, False)
_STAYS = ((), None, False, False)


def _decision(page_type: str, field: str | None, cfg: dict[str, Any]) -> tuple[Any, ...]:
    d = route_for(page_type, field, config=cfg)
    return (d.targets, d.rule, d.sensitive, d.discarded)


@pytest.mark.parametrize("protect", [None, "excluded"])
@pytest.mark.parametrize("routing", [False, True])
def test_every_page_types_contact_values_land_where_they_did(
    protect: str | None, routing: bool
) -> None:
    cfg = _operator_config(protect=protect)
    cfg["sensitivity"] = {"routing": {"enabled": routing}}
    for field in CONTACT_FIELDS:
        assert _decision("person", field, cfg) == _PERSON_FIELD
        # A page's own value stays on its page, whatever the default rule says about the
        # values the engine writes for it.
        for page_type in _NON_PERSON_TYPES:
            assert _decision(page_type, field, cfg) == _STAYS, (page_type, field)
            assert placement_for(cfg, page_type=page_type, field=field, on_page=True).stays_on_page
            # The value the engine writes for it is placed, as the writers have always done.
            assert placement_for(cfg, page_type=page_type, field=field).location == "excluded"
    for page_type in ("person", *_NON_PERSON_TYPES):
        assert _decision(page_type, "nickname", cfg) == _STAYS
        assert _decision(page_type, None, cfg) == (("wiki-markdown-embedded",), None, False, False)
    assert resolve_adapter_for_class("pii", cfg).name == "excluded"
    assert _decision("pii", None, cfg) == (("excluded",), "storage.mapping.pii", True, False)
    decision = route_for_sensitivity_class("pii", cfg)
    if protect is None:
        assert decision is None
    else:
        assert decision is not None
        assert (decision.targets, decision.rule) == (("excluded",), CONTACT_DETAILS_PROTECT_RULE)


def test_a_rule_written_for_every_page_type_moves_a_pages_own_value() -> None:
    cfg = _cfg([{"page_type": "*", "fields": ["badge"], "to": ["vault"]}])
    for page_type in ("person", "company", "concept"):
        decision = route_for(page_type, "badge", config=cfg)
        assert (decision.targets, decision.rule) == (("vault",), "storage.routes[0]")
    assert route_for("company", "nickname", config=cfg).targets == ()


def test_a_field_rule_on_a_type_beats_a_rule_for_every_page_type_in_route_for() -> None:
    cfg = _cfg(
        [
            {"page_type": "person", "fields": ["badge"], "to": ["vault"]},
            {"page_type": "*", "fields": ["badge"], "to": ["vault"]},
        ]
    )
    assert route_for("person", "badge", config=cfg).rule == "storage.routes.person"
    assert route_for("company", "badge", config=cfg).rule == "storage.routes[1]"


def test_the_same_place_from_the_default_and_a_user_rule_moves_the_pages_value() -> None:
    cfg = _cfg(
        [{"page_type": "*", "fields": ["emails"], "to": ["vault"]}], mapping={"pii": "vault"}
    )
    assert route_for("company", "emails", config=cfg).targets == ("vault",)
    assert route_for("company", "phones", config=cfg).targets == ()


def test_an_artifact_name_is_allowed_only_in_its_own_file(tmp_path: Path) -> None:
    planted = tmp_path / "routing.py"
    planted.write_text('NAME = "contact-index"\nCONTACT_INDEX = 1\n')
    assert [t for _, t in _contact_names_in_code(planted, (_NAME,))] == ["CONTACT_INDEX"]
    assert [t for _, t in _contact_names_in_code(planted)] == ["contact-index", "CONTACT_INDEX"]


def test_a_rule_for_every_page_type_that_discards_discards_on_every_page() -> None:
    cfg = _cfg([{"page_type": "*", "fields": ["badge"], "to": []}])
    for page_type in ("person", "company", "concept"):
        decision = route_for(page_type, "badge", config=cfg)
        assert decision.discarded, page_type
        assert decision.targets == ()
        assert decision.rule == "storage.routes[0]"
    assert not route_for("company", "nickname", config=cfg).discarded


def test_off_corpus_adapter_is_read_from_the_placement_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from athenaeum.storage import off_corpus_route

    cfg = _cfg(off_corpus="archive")
    assert off_corpus_route.off_corpus_adapter_for(cfg).name == "archive"  # type: ignore[union-attr]
    asked: list[dict[str, Any]] = []

    def table_says_vault(config: Any, **kwargs: Any) -> Any:
        asked.append(kwargs)
        return athenaeum_storage_placement(location="vault")

    def athenaeum_storage_placement(location: str) -> Any:
        from athenaeum.storage import Placement

        return Placement(location, "off_corpus.adapter", "erasure")

    monkeypatch.setattr(off_corpus_route, "placement_for", table_says_vault)
    # The config still says "archive"; the answer follows the table, not the config key.
    assert off_corpus_route.off_corpus_adapter_for(cfg).name == "vault"  # type: ignore[union-attr]
    assert asked == [{"erasure": True}]
