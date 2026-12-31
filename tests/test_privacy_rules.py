# SPDX-License-Identifier: Apache-2.0
"""Privacy rules: schema, refusals, the shipped rule and detection (athenaeum#3998)."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import privacy_rules, sensitivity, vault_declaration
from athenaeum.doctor import check_class_route_deprecation, check_sleeping_privacy_rules
from athenaeum.privacy_rules import (
    Hit,
    PrivacyRuleError,
    active_rules,
    default_rule,
    detect,
    parse_rules,
)
from athenaeum.storage import (
    HeldPublicWrite,
    PlacementConflictError,
    StorageConfigError,
    UndeclaredVaultDataError,
    compile_placement,
    configured_routes,
    facade_for,
    load_config,
    placement_for,
    require_declared_for_sensitive_read,
    route_for,
    route_for_sensitivity_class,
    undeclared_vault_mappings,
)
from athenaeum.storage.screen import vault_read_targets
from athenaeum.storage_settings import SensitivityRoutingConfigError, resolve_sensitivity_routing
from tests.storage.test_placement import _contact_names_in_code

OFF = {"embedded": False, "recallable": False, "merge_eligible": False}
ON = {"embedded": True, "recallable": True, "merge_eligible": True}


def _vault(root: str, *, sensitive: bool = True, corpus: Any = OFF) -> dict[str, Any]:
    return {
        "backing_store": "markdown",
        "surface_root": root,
        "sensitive": sensitive,
        "corpus_policy": corpus,
    }


ADAPTERS = {
    "vault": _vault("vault"),
    "vault2": _vault("vault2"),
    "team-wiki": _vault("team", sensitive=False, corpus=ON),
    "archive": _vault("archive", sensitive=False),
}


def _rule(name: str = "health", **over: Any) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "name": name,
        "description": "A person's health. A company selling health products is not.",
        "to": {"field": "health_notes", "in": "vault"},
    }
    rule.update(over)
    return {k: v for k, v in rule.items() if v is not ...}


def _page_rule(name: str = "own-pages", **over: Any) -> dict[str, Any]:
    return {"name": name, "select": {"label": "personal"}, "to": {"store": "vault"}, **over}


def _cfg(*rules: Any, **top: Any) -> dict[str, Any]:
    storage = {"history": "none", "adapters": ADAPTERS, **top.pop("storage", {})}
    return {"storage": storage, "privacy": {"rules": list(rules)}, **top}


def _load(root: Path, cfg: dict[str, Any], files: dict[str, str] | None = None) -> dict[str, Any]:
    """Load *cfg* from disk the way a command does, location checks included."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    if files:
        (root / "privacy-rules").mkdir(exist_ok=True)
        for name, text in files.items():
            (root / "privacy-rules" / name).write_text(text, encoding="utf-8")
    loaded = load_config(root)
    configured_routes(loaded)
    return loaded


@pytest.fixture(autouse=True)
def _fresh_warnings() -> None:
    privacy_rules._warn_once.cache_clear()


# --- a good rule -------------------------------------------------------------


def test_a_rule_with_description_detectors_and_one_destination_loads(tmp_path: Path) -> None:
    cfg = _load(tmp_path, _cfg(_rule(detectors=["email"])))
    (rule,) = parse_rules(cfg)
    assert (rule.name, rule.detectors, rule.field, rule.location) == (
        "health",
        ("email",),
        "health_notes",
        "vault",
    )
    placed = placement_for(cfg, page_type="company", field="health_notes")
    assert (placed.location, placed.rule) == ("vault", "privacy.rules[0] ('health')")
    # Readers of the routes see it too, not only the table.
    assert route_for("company", "health_notes", config=cfg).targets == ("vault",)
    assert [r.to for r in configured_routes(cfg)] == [("vault",)]


def test_a_rule_file_is_one_rule_and_is_merged(tmp_path: Path) -> None:
    text = yaml.safe_dump(_rule("from-file"))
    cfg = _load(tmp_path, _cfg(_rule()), {"from-file.yaml": text})
    assert [r.name for r in parse_rules(cfg)] == ["health", "from-file"]
    assert parse_rules(cfg)[1].source == "privacy-rules/from-file.yaml"
    # A store opened from the merged configuration does not add the file twice.
    assert facade_for(tmp_path, cfg) is not None
    (tmp_path / "privacy-rules" / "from-file.yaml").write_text(
        yaml.safe_dump(_rule("renamed")), encoding="utf-8"
    )
    assert [r.name for r in parse_rules(load_config(tmp_path))] == ["health", "renamed"]


def test_a_rule_file_without_athenaeum_yaml_counts(tmp_path: Path) -> None:
    (tmp_path / "privacy-rules").mkdir()
    (tmp_path / "privacy-rules" / "a.yaml").write_text(
        yaml.safe_dump(_rule(to={"field": "notes", "in": "excluded"})), encoding="utf-8"
    )
    assert [r.name for r in parse_rules(load_config(tmp_path))] == ["health"]


@pytest.mark.parametrize("text", ["name: [unclosed", "", "- a\n- b\n"])
def test_a_rule_file_that_cannot_be_used_refuses_the_load(tmp_path: Path, text: str) -> None:
    (tmp_path / "privacy-rules").mkdir()
    (tmp_path / "privacy-rules" / "bad.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(PrivacyRuleError, match=r"privacy-rules/bad\.yaml"):
        load_config(tmp_path)


def test_a_rule_file_that_cannot_be_read_refuses_the_load(tmp_path: Path) -> None:
    (tmp_path / "privacy-rules").mkdir()
    (tmp_path / "privacy-rules" / "gone.yaml").symlink_to(tmp_path / "nowhere")
    with pytest.raises(PrivacyRuleError, match="gone.yaml could not be read"):
        load_config(tmp_path)


# --- the refusals ------------------------------------------------------------

GRAMMAR = [
    pytest.param(["health"], "privacy.rules[0] must be a mapping, got str.", id="M1"),
    pytest.param([_rule(name=...)], "privacy.rules[0] needs a name", id="M2-missing"),
    pytest.param([_rule("Bad_Name")], "privacy.rules[0] needs a name", id="M2-bad"),
    pytest.param([_rule("stricter-note")], "'stricter-note' is reserved", id="M2b-reserved"),
    pytest.param(
        [_rule(), _rule()],
        "Two privacy rules are named 'health' (privacy.rules[0] and privacy.rules[1]).",
        id="M3",
    ),
    pytest.param([_rule(dest=1)], "has unknown key(s) ['dest']. A rule takes name", id="M4"),
    pytest.param(
        [_rule(description=...)],
        "privacy.rules[0] ('health') has no description. The librarian reads it",
        id="M5",
    ),
    pytest.param([_rule(to=...)], "('health') has no destination. Add one", id="M6"),
    pytest.param([_rule(to={})], "has no destination. Add one", id="M6-empty"),
    pytest.param([_rule(to={"in": "vault"})], "has destination 'in'", id="M8-in-alone"),
    pytest.param(
        [_rule(to={"field": "a", "page_type": "b"})],
        "names 2 destinations (field, page_type). One piece of information has one place.",
        id="M7",
    ),
    pytest.param(
        [_rule(to=[{"field": "a"}, {"page_type": "b"}])], "names 2 destinations", id="M7-list"
    ),
    pytest.param(
        [_rule(to="vault")],
        "has destination 'vault'. A destination is one of: field, page_type.",
        id="M8",
    ),
    pytest.param([_rule(to={"store": "vault"})], "rule that selects whole pages", id="store"),
    pytest.param(
        [_page_rule(select={"label": "a", "page_type": "b"})], "exactly one of label", id="M16-two"
    ),
    pytest.param([_page_rule(select="personal")], "exactly one of label", id="M16-text"),
    pytest.param([_page_rule(select={"label": ["a"]})], "exactly one of label", id="M16-list"),
    pytest.param([_page_rule(select={})], "exactly one of label", id="M16-empty"),
    pytest.param([_page_rule(detectors=["email"])], "and no detectors", id="M17-detectors"),
    pytest.param([_page_rule(to={"field": "notes"})], "to: {store: <location>}", id="M17-field"),
    pytest.param(
        [_page_rule(name="contact-details")], "the name of the shipped rule", id="page-shipped"
    ),
    pytest.param(
        [_page_rule(select={"page_type": "auto-memory"})], "built again", id="page-rebuilt"
    ),
    pytest.param([_page_rule(select={"page_type": "*"})], "Name one type", id="page-any-type"),
    pytest.param([_page_rule("health"), _rule()], "Two privacy rules are named", id="M3-page"),
    pytest.param(
        [_page_rule(), _page_rule("b", select={"label": "PERSONAL"}, to={"store": "vault2"})],
        "A page has one place",
        id="page-two-stores",
    ),
    pytest.param(
        [_rule(detectors=["emial"])],
        "names detector 'emial', which is not registered. Known detectors: email, phone, "
        "street-address.",
        id="M10",
    ),
    pytest.param([_rule(detectors="email")], "Write a list of names", id="detectors-shape"),
]


@pytest.mark.parametrize(("rules", "message"), GRAMMAR)
def test_a_bad_rule_is_refused_by_load_config(
    tmp_path: Path, rules: list[Any], message: str
) -> None:
    (tmp_path / "athenaeum.yaml").write_text(yaml.safe_dump(_cfg(*rules)), encoding="utf-8")
    with pytest.raises(PrivacyRuleError) as caught:
        load_config(tmp_path)
    assert message in str(caught.value)
    assert isinstance(caught.value, StorageConfigError)


def test_a_labels_block_with_an_order_alone_is_refused(tmp_path: Path) -> None:
    cfg = _cfg()
    cfg["privacy"]["labels"] = {"order": ["open"]}
    with pytest.raises(StorageConfigError, match="needs order, unlabelled and private_part"):
        _load(tmp_path, cfg)


@pytest.mark.parametrize(
    ("labels", "message"),
    [
        ({"key": ""}, "needs a key"),
        ({}, "needs a key"),
        (["access"], "must be a mapping"),
    ],
)
def test_a_labels_block_names_a_key_and_nothing_else(
    tmp_path: Path, labels: Any, message: str
) -> None:
    cfg = _cfg()
    cfg["privacy"]["labels"] = labels
    with pytest.raises(PrivacyRuleError, match=message):
        _load(tmp_path, cfg)


@pytest.mark.parametrize(
    ("store", "message"),
    [
        ("gone", "sends pages to unknown location 'gone'"),
        ("team-wiki", "'team-wiki', which is searchable"),
        ("archive", "'archive', which is not marked sensitive: true"),
    ],
)
def test_a_page_rule_needs_a_private_store(store: str, message: str) -> None:
    with pytest.raises(PrivacyRuleError, match=message):
        configured_routes(_cfg(_page_rule(to={"store": store})))


def test_a_page_rule_is_no_rule_for_values() -> None:
    """The librarian is never asked about one, and nothing is flagged for it."""
    cfg = _cfg(_page_rule(), _rule())
    assert [rule.name for rule in parse_rules(cfg)] == ["health"]
    assert [rule.name for rule in active_rules(cfg)] == ["contact-details", "health"]
    assert [rule.name for rule in privacy_rules.page_rules(cfg).rules] == ["own-pages"]


def test_a_type_rule_is_a_whole_page_route_and_a_label_rule_is_none() -> None:
    by_type = _page_rule("staff", select={"page_type": "staff-file"})
    routes = configured_routes(_cfg(by_type, _page_rule()))
    assert [(r.page_type, r.fields, r.to) for r in routes] == [("staff-file", None, ("vault",))]
    clash = _cfg(by_type)
    clash["storage"]["routes"] = [{"page_type": "staff-file", "to": "vault2"}]
    with pytest.raises(PlacementConflictError, match="One piece of information has one place"):
        configured_routes(clash)


def test_a_misspelt_block_key_is_not_silently_ignored(tmp_path: Path) -> None:
    cfg = _cfg()
    cfg["privacy"] = {"rule": [_rule()]}
    with pytest.raises(PrivacyRuleError, match=r"unknown key\(s\) \['rule'\]"):
        _load(tmp_path, cfg)


def test_a_duplicate_across_config_and_file_names_both(tmp_path: Path) -> None:
    with pytest.raises(PrivacyRuleError) as caught:
        _load(tmp_path, _cfg(_rule()), {"health.yaml": yaml.safe_dump(_rule())})
    assert "(privacy.rules[0] and privacy-rules/health.yaml). Rename one." in str(caught.value)


PLACES = [
    pytest.param(
        _cfg(_rule(to={"field": "health_notes"})),
        "sends matches to field 'health_notes', but no setting keeps that field off the page",
        id="M11-field",
    ),
    pytest.param(
        _cfg(
            _rule(to={"field": "health_notes"}),
            storage={
                "routes": [{"page_type": "person", "fields": ["health_notes"], "to": "vault"}]
            },
        ),
        "would stay public",
        id="M11-one-type-is-not-enough",
    ),
    pytest.param(
        _cfg(_rule(to={"page_type": "client-confidential"})),
        "sends matches to page type 'client-confidential', but no setting keeps",
        id="M11-page-type",
    ),
    pytest.param(
        _cfg(_rule(to={"field": "health_notes", "in": "team-wiki"})),
        "sends matches to location 'team-wiki', which is searchable.",
        id="M12-field",
    ),
    pytest.param(
        _cfg(
            _rule(to={"page_type": "memo"}),
            storage={"mapping": {"memo": "team-wiki"}},
        ),
        "which is searchable",
        id="M12-page-type",
    ),
    pytest.param(
        _cfg(_rule(to={"field": "health_notes", "in": "archive"})),
        "which is not marked sensitive: true",
        id="M12-unmarked",
    ),
    pytest.param(
        _cfg(_rule(to={"field": "health_notes", "in": "privat-vault"})),
        "names unknown location 'privat-vault'. Known locations: ",
        id="M13",
    ),
    pytest.param(
        _cfg(_rule(to={"page_type": "memo"}), storage={"mapping": {"memo": "nowhere-vault"}}),
        "names unknown location 'nowhere-vault'",
        id="M13-from-a-setting",
    ),
    pytest.param(
        _cfg(
            _rule(),
            storage={"routes": [{"page_type": "*", "fields": ["health_notes"], "to": "vault2"}]},
        ),
        "privacy.rules[0] ('health') places it at 'vault'",
        id="M14",
    ),
    pytest.param(
        _cfg(_rule(), _rule("money", to={"field": "salary", "in": "vault2"})),
        "share one location",
        id="two-field-locations",
    ),
    pytest.param(
        _cfg(
            _rule("secret"),
            sensitivity={"classes": {"secret": {"read_policy": {"access": "open"}}}},
            storage={"mapping": {"secret": "vault2"}},
        ),
        "Privacy rule 'secret' has the name of a sensitivity class stored in 'vault2', but "
        "sends matches to 'vault'.",
        id="M2b",
    ),
]


@pytest.mark.parametrize(("cfg", "message"), PLACES)
def test_a_rule_without_one_private_place_is_refused(
    tmp_path: Path, cfg: dict[str, Any], message: str
) -> None:
    with pytest.raises(PrivacyRuleError) as caught:
        _load(tmp_path, cfg)
    assert message in str(caught.value)


def test_a_placement_clash_is_still_a_placement_conflict(tmp_path: Path) -> None:
    cfg = _cfg(
        _rule(to={"field": "contact_details", "in": "vault"}),
        storage={"mapping": {"pii": "vault2"}},
    )
    with pytest.raises(PlacementConflictError, match="Nothing was moved"):
        _load(tmp_path, cfg)


def test_a_bad_location_stops_the_store_opening(tmp_path: Path) -> None:
    cfg = _cfg(_rule(to={"field": "health_notes"}))
    with pytest.raises(PrivacyRuleError):
        facade_for(tmp_path, cfg)


def test_detector_routed_two_ways_is_refused_at_load(tmp_path: Path) -> None:
    cfg = _cfg(
        _rule(detectors=["email"]),
        sensitivity={"routing": {"enabled": True}},
        storage={"routes": [{"sensitivity_class": "pii", "to": "vault2"}]},
    )
    with pytest.raises(PrivacyRuleError) as caught:
        _load(tmp_path, cfg)
    assert (
        "Detector 'email' is routed by sensitivity class 'pii' to 'vault2' and by "
        "privacy.rules[0] ('health') to 'vault'."
    ) in str(caught.value)


@pytest.mark.parametrize("routed_to", ["vault", "vault2"])
def test_the_shipped_rule_never_clashes_with_a_class_route(tmp_path: Path, routed_to: str) -> None:
    cfg = _cfg(
        _rule(),
        sensitivity={"routing": {"enabled": True}},
        storage={"routes": [{"sensitivity_class": "pii", "to": routed_to}]},
    )
    _load(tmp_path, cfg)


# --- the shipped rule --------------------------------------------------------


@pytest.mark.parametrize("contact", [None, "readable", {"protect": "excluded"}])
def test_the_shipped_rule_is_on_whatever_the_contact_choice(contact: Any) -> None:
    cfg: dict[str, Any] = {}
    if contact is not None:
        cfg["access"] = {"version": 2, "contact_details": contact}
    (rule,) = active_rules(cfg)
    assert (rule.name, rule.field, rule.shipped) == ("contact-details", "contact_details", True)
    assert rule.detectors == ("email", "phone", "street-address")
    assert rule.detectors == tuple(sensitivity.available_classes({})["pii"].recognizers)
    assert "email address" in rule.description


def test_the_shipped_rule_adds_nothing_to_the_placement_table() -> None:
    assert compile_placement({}).entries == ()


def test_redefining_the_shipped_rule_replaces_it_and_can_turn_it_off(tmp_path: Path) -> None:
    off = _rule("contact-details", to={"field": "contact_details"}, detectors=[])
    cfg = _load(tmp_path, _cfg(off))
    (rule,) = active_rules(cfg)
    assert (rule.shipped, rule.detectors) == (False, ())
    assert detect(active_rules(cfg), "ada@example.com") == []


def test_a_contact_field_group_with_a_location_expands(tmp_path: Path) -> None:
    cfg = _load(tmp_path, _cfg(_rule(to={"field": "contact_details", "in": "vault"})))
    for name in ("emails", "phones", "former_emails", "alt_emails"):
        assert placement_for(cfg, page_type="company", field=name).location == "vault"
    assert placement_for(cfg, page_type="company", field="contact_details").stays_on_page


def test_a_rule_without_in_uses_the_setting_that_keeps_the_field(tmp_path: Path) -> None:
    routes = [{"page_type": "*", "fields": ["health_notes"], "to": "vault"}]
    _load(tmp_path, _cfg(_rule(to={"field": "health_notes"}), storage={"routes": routes}))


# --- detection flags and nothing else -----------------------------------------

TEXT = "Write to ada@example.com or visit 123 Maple Street."


def test_detect_reports_every_rule_that_flags_a_span() -> None:
    cfg = _cfg(_rule(detectors=["email"]))
    hits = detect(active_rules(cfg), TEXT)
    start = TEXT.index("ada@")
    span = (start, start + len("ada@example.com"))
    assert [h for h in hits if h.span == span] == [
        Hit("contact-details", "email", span),
        Hit("health", "email", span),
    ]


def test_a_detector_that_raises_is_flagged_not_clean(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken:
        name = "broken"

        def detect(self, *, text: str, frontmatter: Any) -> list[Any]:
            raise RuntimeError(text)

    monkeypatch.setattr(
        sensitivity, "_REGISTERED_RECOGNIZERS", dict(sensitivity._REGISTERED_RECOGNIZERS)
    )
    sensitivity.register_recognizer(Broken())
    rules = parse_rules(_cfg(_rule(detectors=["broken"])))
    assert detect(rules, TEXT) == [Hit("health", "broken", None)]
    assert "ada@" not in caplog.text


def test_detector_match_without_decision_holds_the_page(tmp_path: Path) -> None:
    """A match alone moves nothing and changes nothing; the page is not written (athenaeum#4002)."""
    cfg = _load(tmp_path, _cfg(_rule(detectors=["email", "phone", "street-address"])))
    (tmp_path / "wiki").mkdir()
    page = f"---\nuid: aaaa0001\ntype: person\nname: Ada Example\n---\n\n{TEXT}\n"
    store = facade_for(tmp_path, cfg)
    with pytest.raises(HeldPublicWrite):
        store.pages.put("ada.md", page.encode("utf-8"), page_type="person")
    assert detect(active_rules(cfg), page)
    assert not (tmp_path / "wiki" / "ada.md").exists()
    assert not list((tmp_path / "vault").rglob("*.md"))


def test_a_rule_without_detectors_says_so_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        _load(tmp_path, _cfg(_rule()))
        load_config(tmp_path)
    assert caplog.text.count("has no detectors, so nothing is flagged for it automatically") == 1


# --- routing by sensitivity class is deprecated -------------------------------


def _class_route_cfg(**top: Any) -> dict[str, Any]:
    return {
        "storage": {
            "history": "none",
            "adapters": ADAPTERS,
            "routes": [{"sensitivity_class": "pii", "to": "vault"}],
        },
        "sensitivity": {"routing": {"enabled": True}},
        **top,
    }


def test_class_route_warns_and_still_routes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        cfg = _load(tmp_path, _class_route_cfg())
        (tmp_path / "wiki").mkdir()
        store = facade_for(tmp_path, cfg)
        store.pages.put("n.md", f"---\nuid: aaaa0001\ntype: note\n---\n\n{TEXT}\n".encode())
        configured_routes(cfg)
    written = (tmp_path / "wiki" / "n.md").read_text(encoding="utf-8")
    assert "ada@example.com" not in written and "[sensitive:pii:" in written
    assert list((tmp_path / "vault").rglob("*.md"))
    assert caplog.text.count("sensitivity class 'pii' routes values found in text") == 1
    assert (
        "routing on a pattern match will be refused in 0.42.0. Use a privacy rule instead"
        in caplog.text
    )
    advice = "Rules act only on the text of pages so far, so keep the class route"
    assert advice in caplog.text
    (row,) = check_class_route_deprecation(cfg)
    assert row.status == "warn" and "'pii'" in row.detail


@pytest.mark.parametrize(
    "cfg",
    [
        {},
        {"storage": {"mapping": {"pii": "excluded"}}},
        _class_route_cfg(access={"version": 2, "contact_details": "readable"}),
    ],
)
def test_no_deprecation_warning_without_value_routing(
    tmp_path: Path, cfg: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        facade_for(tmp_path, _load(tmp_path, cfg))
    assert "deprecated" not in caplog.text
    assert check_class_route_deprecation(cfg) == []


def test_protect_is_told_what_it_will_mean(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = {"access": {"version": 2, "contact_details": {"protect": "excluded"}}}
    with caplog.at_level(logging.WARNING):
        facade_for(tmp_path, _load(tmp_path, cfg))
    assert "will mean this privacy rule instead" in caplog.text


@pytest.mark.parametrize("mapped", [False, True])
@pytest.mark.parametrize("class_name", ["pii", "trade_secret"])
def test_following_the_printed_advice_keeps_stored_values_readable(
    tmp_path: Path, class_name: str, mapped: bool
) -> None:
    cfg = _class_route_cfg()
    cfg["storage"]["routes"] = [{"sensitivity_class": class_name, "to": "vault"}]
    if mapped:
        cfg["storage"]["mapping"] = {class_name: "vault"}
    if class_name != "pii":
        cfg["sensitivity"] = {
            "routing": {"enabled": True, "classes": {"pii": {"action": "off"}}},
            "classes": {class_name: {"read_policy": {"access": "open"}}},
        }
    (message,) = _notices(cfg)
    block, tail = message.split("instead: \n")[1].split("\nRules act only")
    printed = yaml.safe_load(block)
    # Exactly what the message says, read as YAML text the way an operator pastes it.
    off = tail.split("set sensitivity.routing.classes.")[1].split('"off"')[0]
    assert off == f"{class_name}.action: "
    switched = yaml.safe_load(f'{class_name}: {{action: "off"}}')
    cfg["privacy"] = printed["privacy"]
    cfg["sensitivity"]["routing"].setdefault("classes", {}).update(switched)
    if class_name == "pii":
        cfg["storage"]["mapping"] = printed["storage"]["mapping"]
        del cfg["storage"]["routes"]
    else:
        with pytest.raises(PrivacyRuleError, match="has no description"):
            _load(tmp_path / "unwritten", cfg)
        cfg["privacy"]["rules"][0]["description"] = "Unreleased product plans."
    loaded = _load(tmp_path, cfg)
    assert undeclared_vault_mappings(loaded) == ()
    assert vault_read_targets(class_name, loaded) == ("vault",)
    assert (
        _notices(loaded)
        == []
    )


def _notices(cfg: dict[str, Any]) -> list[str]:
    table = compile_placement(cfg)
    return privacy_rules.deprecation_notices(
        cfg,
        lambda name: table.placement_for(value_class=name),
        lambda name: route_for_sensitivity_class(name, cfg) is not None,
    )


def _routing(written: str) -> dict[str, Any]:
    return yaml.safe_load(
        f"sensitivity:\n  routing:\n    classes:\n      pii:\n        action: {written}\n"
    )


@pytest.mark.parametrize(
    "written, action",
    [
        ('"off"', "off"),
        ("", "route"),
        ("yes", "route"),
        ("on", "route"),
        ("true", "route"),
        ("True", "route"),
    ],
)
def test_an_action_is_read_as_it_was_before(written: str, action: str) -> None:
    assert resolve_sensitivity_routing(_routing(written))["classes"]["pii"]["action"] == action


@pytest.mark.parametrize("written", ["off", "no", "false", "OFF"])
def test_an_unquoted_off_is_refused_and_says_what_happened(written: str) -> None:
    with pytest.raises(SensitivityRoutingConfigError) as caught:
        resolve_sensitivity_routing(_routing(written))
    text = str(caught.value)
    assert "sensitivity.routing.classes.pii.action" in text
    assert "ignored until now and the class was still routed" in text
    assert 'action: "off"' in text and "action: route" in text


@pytest.mark.parametrize("written", ["0", "[off]", "{}", "offf"])
def test_any_other_action_is_refused(written: str) -> None:
    with pytest.raises(SensitivityRoutingConfigError, match="is invalid"):
        resolve_sensitivity_routing(_routing(written))


@pytest.mark.parametrize("protect", [False, True])
def test_advice_for_a_class_placed_only_by_mapping_names_no_route(protect: bool) -> None:
    cfg = yaml.safe_load(
        """
        storage:
          history: none
          mapping: {trade_secret: vault}
        sensitivity:
          routing: {enabled: true, classes: {pii: {action: "off"}}}
          classes: {trade_secret: {read_policy: {access: open}}}
        """
    )
    cfg["storage"]["adapters"] = ADAPTERS
    if protect:
        cfg["access"] = {"version": 2, "contact_details": {"protect": "vault"}}
        cfg["sensitivity"]["routing"]["classes"].pop("pii")
    messages = _notices(cfg)
    (message,) = [m for m in messages if m.startswith("sensitivity class 'trade_secret'")]
    assert "class route" not in message
    assert "keep storage.mapping.trade_secret" in message
    cfg["sensitivity"]["routing"]["classes"]["trade_secret"] = {"action": "off"}
    assert vault_read_targets("trade_secret", cfg) == ("vault",)


def test_advice_for_contacts_placed_only_by_mapping_names_no_route() -> None:
    cfg = yaml.safe_load(
        "storage: {history: none, mapping: {pii: vault}}\nsensitivity: {routing: {enabled: true}}\n"
    )
    cfg["storage"]["adapters"] = ADAPTERS
    (message,) = _notices(cfg)
    assert "class route" not in message


def test_the_printed_advice_quotes_off() -> None:
    cfg = _class_route_cfg()
    (message,) = _notices(cfg)
    assert 'action: "off"' in message
    assert "already on pages" not in message
    guide = Path(__file__).parents[1] / "docs" / "guides" / "privacy-rules.md"
    assert 'action: "off"' in guide.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "name", ["health.yml", "health.YAML", "health.Yml", "README-health.yaml", "readme.YML"]
)
def test_any_yaml_ending_is_read(tmp_path: Path, name: str) -> None:
    (tmp_path / "privacy-rules").mkdir()
    (tmp_path / "privacy-rules" / name).write_text(yaml.safe_dump(_rule()), encoding="utf-8")
    loaded = _load(tmp_path, _cfg())
    assert "health" in [r.name for r in active_rules(loaded)]


@pytest.mark.parametrize(
    "name", ["health.yaml.bak", "health", "health.json", "team/health.yaml", "a/b/health.txt"]
)
def test_a_file_that_would_not_be_read_refuses_the_load(tmp_path: Path, name: str) -> None:
    path = tmp_path / "privacy-rules" / name
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(_rule()), encoding="utf-8")
    with pytest.raises(PrivacyRuleError, match=re.escape(f"privacy-rules/{name}")):
        _load(tmp_path, _cfg())


@pytest.mark.parametrize("name", ["link", "team/link"])
def test_a_linked_folder_refuses_the_load(tmp_path: Path, name: str) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "health.yaml").write_text(yaml.safe_dump(_rule()), encoding="utf-8")
    link = tmp_path / "privacy-rules" / name
    link.parent.mkdir(parents=True)
    link.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(PrivacyRuleError, match=f"privacy-rules/{name} is a link to a folder"):
        _load(tmp_path, _cfg())


@pytest.mark.parametrize(
    "name",
    [
        "health.yaml~",
        "health.bak~",
        "#health.yaml#",
        "4913",
        "Icon\r",
        "team/4913",
        "team/health.yaml~",
        "README.txt",
    ],
)
def test_editor_and_finder_leftovers_are_ignored(tmp_path: Path, name: str) -> None:
    path = tmp_path / "privacy-rules" / name
    path.parent.mkdir(parents=True)
    path.write_text("not a rule", encoding="utf-8")
    loaded = _load(tmp_path, _cfg())
    assert [r.name for r in active_rules(loaded)] == ["contact-details"]


@pytest.mark.parametrize(
    "name", ["health.orig", "health.txt", "health.bak", "#health", "4913a", "team/README.yaml"]
)
def test_other_leftovers_still_refuse_the_load(tmp_path: Path, name: str) -> None:
    path = tmp_path / "privacy-rules" / name
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(_rule()), encoding="utf-8")
    with pytest.raises(PrivacyRuleError, match=re.escape(f"privacy-rules/{name}")):
        _load(tmp_path, _cfg())


def test_notes_beside_the_rules_are_ignored(tmp_path: Path) -> None:
    folder = tmp_path / "privacy-rules"
    (folder / ".git").mkdir(parents=True)
    (folder / "empty").mkdir()
    for name in ("README.md", "readme", ".health.yaml.swp", ".git/config", "empty/README.md"):
        (folder / name).write_text("not a rule", encoding="utf-8")
    loaded = _load(tmp_path, _cfg())
    assert [r.name for r in active_rules(loaded)] == ["contact-details"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any folder")
def test_an_unreadable_rules_folder_refuses_the_load(tmp_path: Path) -> None:
    folder = tmp_path / "privacy-rules"
    folder.mkdir()
    folder.chmod(0)
    try:
        with pytest.raises(PrivacyRuleError, match="privacy-rules/ could not be read"):
            _load(tmp_path, _cfg())
    finally:
        folder.chmod(0o755)


@pytest.mark.parametrize(
    "field, class_name, declared",
    [
        ("health_notes", "pii", False),
        ("contact_details", "pii", True),
        ("contact_details", "trade_secret", False),
    ],
)
def test_a_privacy_rule_declares_only_the_fields_it_keeps(
    tmp_path: Path, field: str, class_name: str, declared: bool
) -> None:
    rule = _rule(name="x", to={"field": field, "in": "vault"})
    loaded = _load(tmp_path, _cfg(rule, storage={"mapping": {class_name: "vault"}}))
    assert (undeclared_vault_mappings(loaded) == ()) is declared
    if not declared:
        with pytest.raises(UndeclaredVaultDataError):
            require_declared_for_sensitive_read(loaded)


def test_a_rewritten_contact_rule_cannot_send_contacts_somewhere_searchable(
    tmp_path: Path,
) -> None:
    rule = _rule(name="contact-details", detectors=["email"], to={"field": "contact_details"})
    cfg = _cfg(rule, storage={"mapping": {"pii": "wiki-markdown-embedded"}})
    with pytest.raises(PrivacyRuleError, match="which is searchable"):
        configured_routes(_load(tmp_path, cfg))


@pytest.mark.parametrize("field", sorted(vault_declaration._PAGE_ONLY_FIELDS))
def test_a_field_that_belongs_on_the_page_is_refused(tmp_path: Path, field: str) -> None:
    with pytest.raises(PrivacyRuleError, match=rf"'health'.*'{field}', which belongs on"):
        _load(tmp_path, _cfg(_rule(to={"field": field, "in": "vault"})))


def test_the_page_only_fields_match_the_vault_check() -> None:
    assert privacy_rules._PAGE_ONLY_FIELDS == vault_declaration._PAGE_ONLY_FIELDS


def test_a_field_rule_and_a_type_route_each_keep_their_place(tmp_path: Path) -> None:
    routes = [{"page_type": "person", "fields": ["emails"], "to": "vault2"}]
    cfg = _load(tmp_path, _cfg(_rule(), storage={"routes": routes}))
    for field, location in (("health_notes", "vault"), ("emails", "vault2")):
        assert route_for("person", field, config=cfg).targets == (location,)
        assert placement_for(cfg, page_type="person", field=field).location == location
    assert route_for("company", "health_notes", config=cfg).targets == ("vault",)


def test_the_file_list_key_cannot_be_written_by_hand(tmp_path: Path) -> None:
    cfg = _cfg()
    cfg["privacy"]["rule_files"] = {"0": "x"}
    with pytest.raises(PrivacyRuleError, match=r"unknown key\(s\) \['rule_files'\]"):
        _load(tmp_path, cfg)


# --- no contact literal in the placement policy -------------------------------


def test_no_contact_literal_in_storage_placement() -> None:
    root = Path(__file__).parents[1] / "src/athenaeum/storage"
    for name in ("placement.py", "place.py", "routing.py"):
        assert _contact_names_in_code(root / name) == [], name


def test_doctor_names_the_rules_a_class_route_puts_to_sleep() -> None:
    assert check_sleeping_privacy_rules({}) == []
    (row,) = check_sleeping_privacy_rules(
        {
            "storage": {"mapping": {"pii": "excluded"}},
            "access": {"contact_details": {"protect": "excluded"}},
        }
    )
    assert row.status == "ok"
    assert "'contact-details' does not act on email" in row.detail
    assert "class 'pii' routes those values by pattern" in row.detail


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("Clone git@github.com:team/code.git today.", []),
        ("Clone git@host.example.com:team/code.git today.", []),
        ("Then ssh deploy@host.example.com and look.", []),
        ("Write git@host.example.com: she reads it.", ["git@host.example.com"]),
        ("Write deploy@host.example.com today.", ["deploy@host.example.com"]),
        ("She lives at 12 Harbour Road.", ["12 Harbour Road"]),
        ("She lives at 12 Harbour St. today.", ["12 Harbour St."]),
    ],
)
def test_what_is_no_value(text: str, values: list[str]) -> None:
    hits = detect([default_rule()], text)
    assert [text[h.span[0] : h.span[1]] for h in hits if h.span] == values
