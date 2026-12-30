"""A ``storage.routes`` rule names one destination (athenaeum#3526).

Multi-destination routes (athenaeum#3169) are removed: a config listing several
destinations is refused at load with the fix printed, and ``athenaeum doctor``
still reads such a config for one release so leftover copies can be found.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum import doctor
from athenaeum.sensitivity_routing import SensitivityRoutingError
from athenaeum.status import format_status, status
from athenaeum.storage import (
    StorageConfigError,
    configured_routes,
    facade_for,
    legacy_multi_destination_routes,
    resolve_adapter_for_class,
    route_for,
    route_for_sensitivity_class,
    route_target_summary,
)
from tests.reader_support import reader_over


def _store(root: Path) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


_OPENER: Any = None


@pytest.fixture(autouse=True)
def _opener(open_test_store: Any) -> Any:
    """Route ``_detached`` through the ``open_test_store`` fixture, closing its stores."""
    global _OPENER
    _OPENER = open_test_store
    yield
    _OPENER = None


def _detached(root: Path) -> Any:
    """A real store over *root*; the doctor checks only read through it."""
    return _OPENER(root)


UID = "person-alex"
OFF = {"embedded": False, "recallable": False, "merge_eligible": False}
ON = {"embedded": True, "recallable": True, "merge_eligible": True}


def _adapters(tmp_path: Path) -> dict[str, Any]:
    def vault(root: str, **kw: Any) -> dict[str, Any]:
        return {
            "backing_store": "markdown",
            "surface_root": root,
            "corpus_policy": OFF,
            "sensitive": True,
            **kw,
        }

    return {
        "vault_a": vault("vault_a"),
        "vault_b": vault("vault_b"),
        # Its own git repository, outside the knowledge root's tree.
        "vault_git": vault(str(tmp_path / "gitrepo" / "vault")),
        "archive": {"backing_store": "markdown", "surface_root": "archive", "corpus_policy": OFF},
        "shared": {"backing_store": "markdown", "surface_root": "shared", "corpus_policy": ON},
    }


def _cfg(tmp_path: Path, routes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"storage": {"adapters": _adapters(tmp_path), "routes": routes}}


FIELD_RULE = {"page_type": "person", "fields": ["emails", "ssn"], "to": ["vault_a", "vault_b"]}


def _knowledge(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir(parents=True)
    return tmp_path


def _write_record(root: Path, vault: str, name: str, text: str) -> None:
    path = root / vault / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- refusal at load -------------------------------------------------------------


@pytest.mark.parametrize(
    "rule",
    [
        FIELD_RULE,
        {"page_type": "diary", "to": ["vault_a", "vault_b"]},
        {"sensitivity_class": "secret", "to": ["vault_a", "vault_b"]},
        {"page_type": "diary", "to": ["vault_a", "vault_a"]},
    ],
    ids=["field-rule", "whole-page-type", "sensitivity-class", "same-name-twice"],
)
def test_two_targets_refused_at_load_naming_the_first(tmp_path: Path, rule: dict[str, Any]) -> None:
    cfg = _cfg(tmp_path, [rule])
    with pytest.raises(StorageConfigError) as err:
        configured_routes(cfg)
    message = str(err.value)
    assert "storage.routes[0]" in message
    assert "one destination" in message
    # The fix is printed, and it keeps the first: the one reads already use.
    assert "to: [vault_a]" in message
    assert "athenaeum doctor" in message


def test_every_resolver_refuses_a_multi_destination_config(tmp_path: Path) -> None:
    cfg = _cfg(
        tmp_path, [FIELD_RULE, {"sensitivity_class": "secret", "to": ["vault_a", "vault_b"]}]
    )
    for call in (
        lambda: route_for("person", "emails", config=cfg),
        lambda: route_for_sensitivity_class("secret", cfg),
        lambda: resolve_adapter_for_class("routes.person", cfg),
        lambda: route_target_summary(cfg, tmp_path),
    ):
        with pytest.raises(StorageConfigError, match="one destination"):
            call()


def test_the_second_of_two_rules_is_named_by_its_index(tmp_path: Path) -> None:
    cfg = _cfg(
        tmp_path,
        [
            {"page_type": "diary", "to": ["vault_a"]},
            {"sensitivity_class": "secret", "to": ["vault_b", "vault_a"]},
        ],
    )
    with pytest.raises(StorageConfigError, match=r"storage\.routes\[1\].*to: \[vault_b\]"):
        configured_routes(cfg)


def test_scalar_to_is_one_destination(tmp_path: Path) -> None:
    cfg = _cfg(
        tmp_path,
        [
            {"page_type": "diary", "to": "vault_a"},
            {"sensitivity_class": "secret", "to": ["vault_b"]},
            {"page_type": "junk", "to": []},
        ],
    )
    routes = configured_routes(cfg)
    assert [r.to for r in routes] == [("vault_a",), ("vault_b",), ()]
    assert route_for("diary", config=cfg).targets == ("vault_a",)
    assert route_for("junk", config=cfg).discarded


def test_a_scalar_that_is_not_a_name_is_still_refused(tmp_path: Path) -> None:
    for bad in ("", "  ", 3, None):
        cfg = _cfg(tmp_path, [{"page_type": "diary", "to": bad}])
        with pytest.raises(StorageConfigError, match=r"storage\.routes\[0\] to must be"):
            configured_routes(cfg)


def test_the_validity_rules_for_one_destination_are_unchanged(tmp_path: Path) -> None:
    ok = _cfg(tmp_path, [{**FIELD_RULE, "to": ["vault_a"]}])
    assert configured_routes(ok)[0].to == ("vault_a",)
    assert route_for("person", "emails", config=ok).targets == ("vault_a",)
    # A field rule still needs a sensitive destination.
    bad = _cfg(tmp_path, [{**FIELD_RULE, "to": ["archive"]}])
    with pytest.raises(StorageConfigError, match="sensitive"):
        configured_routes(bad)
    unknown = _cfg(tmp_path, [{**FIELD_RULE, "to": ["nowhere"]}])
    with pytest.raises(StorageConfigError, match="unknown location"):
        configured_routes(unknown)


# --- doctor reads an old config for one release ----------------------------------------


def test_legacy_reader_lists_only_the_multi_destination_rules(tmp_path: Path) -> None:
    cfg = _cfg(
        tmp_path,
        [
            {"page_type": "diary", "to": ["vault_a"]},
            {"sensitivity_class": "secret", "to": ["vault_b", "vault_a"]},
            FIELD_RULE,
        ],
    )
    rules = legacy_multi_destination_routes(cfg)
    assert [(r.index, r.to) for r in rules] == [
        (1, ("vault_b", "vault_a")),
        (2, ("vault_a", "vault_b")),
    ]
    assert (
        legacy_multi_destination_routes(_cfg(tmp_path, [{**FIELD_RULE, "to": ["vault_a"]}])) == ()
    )
    assert legacy_multi_destination_routes({}) == ()


def test_doctor_reports_leftovers_for_a_multi_target_config(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    cfg = _cfg(tmp_path, [FIELD_RULE])
    both = f"---\nuid: {UID}\nemails: [alex@example.org]\n---\n"
    _write_record(root, "vault_a", f"{UID}.md", both)
    _write_record(root, "vault_b", f"{UID}.md", both)
    result = doctor.check_multi_target_divergence(cfg, _detached(root))
    assert result.status == "fail"
    # The config problem is named, with the fix; so is the leftover copy.
    assert "storage.routes[0]" in result.detail and "keep 'vault_a'" in result.detail
    assert "1 leftover copy(ies) on 'vault_b'" in result.detail
    assert "diff -rqs" in (result.fix or "")
    assert f"{UID}.md" not in result.detail and "alex@example.org" not in result.detail
    assert "to: [vault_a]" in (result.fix or "")


def test_doctor_flags_a_leftover_the_kept_destination_lacks(tmp_path: Path) -> None:
    """Removing the other destination would lose it, so it is called out apart."""
    root = _knowledge(tmp_path)
    cfg = _cfg(tmp_path, [FIELD_RULE])
    both = f"---\nuid: {UID}\nemails: [alex@example.org]\n---\n"
    _write_record(root, "vault_a", f"{UID}.md", both)
    _write_record(root, "vault_b", f"{UID}.md", both)
    # An out-of-band edit leaves the value only on the later destination.
    _write_record(root, "vault_a", f"{UID}.md", f"---\nuid: {UID}\nemails: []\n---\n")
    result = doctor.check_multi_target_divergence(cfg, _detached(root))
    assert result.status == "fail"
    assert "only on 'vault_b'" in result.detail and "emails" in result.detail
    assert "alex@example.org" not in result.detail

    (root / "vault_a" / f"{UID}.md").unlink()
    assert "only on 'vault_b'" in doctor.check_multi_target_divergence(cfg, _detached(root)).detail


def test_multi_target_divergence_finds_owner_keyed_records(tmp_path: Path) -> None:
    """A class's record at ``records/<type>/<uid>/<id>.md`` is found by its class field
    (athenaeum#3664): the path no longer carries the class."""
    cfg = _cfg(tmp_path, [{"sensitivity_class": "secret", "to": ["vault_a", "vault_b"]}])
    owned = f"records/person/0123456789abcdef/{'ab' * 16}.md"
    foreign = f"records/person/0123456789abcdef/{'cd' * 16}.md"
    for vault in ("vault_a", "vault_b"):
        _write_record(tmp_path, vault, owned, "---\nsensitivity_class: secret\n---\nvalue\n")
    # Another class: not this route's concern.
    _write_record(tmp_path, "vault_b", foreign, "---\nsensitivity_class: other-class\n---\nv\n")
    both = doctor.check_multi_target_divergence(cfg, _detached(tmp_path))
    assert both.status == "fail" and "1 leftover copy(ies) on 'vault_b'" in both.detail
    assert owned not in both.detail
    assert "only on" not in both.detail

    (tmp_path / "vault_a" / owned).unlink()
    result = doctor.check_multi_target_divergence(cfg, _detached(tmp_path))
    assert result.status == "fail"
    assert "1 record(s) only on 'vault_b'" in result.detail
    assert owned not in result.detail and foreign not in result.detail


def test_doctor_is_ok_without_a_multi_destination_rule(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, [{**FIELD_RULE, "to": ["vault_a"]}])
    assert doctor.check_multi_target_divergence(cfg, _detached(tmp_path)).status == "ok"
    assert doctor.check_multi_target_divergence({}, _detached(tmp_path)).status == "ok"


def test_doctor_names_an_unknown_location_of_a_legacy_rule(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, [{**FIELD_RULE, "to": ["vault_a", "gone"]}])
    result = doctor.check_multi_target_divergence(cfg, _detached(tmp_path))
    assert result.status == "fail" and "gone" in result.detail


@pytest.mark.usefixtures("cron_host")
def test_the_whole_doctor_runs_on_a_multi_destination_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every check still returns a result; only the multi-destination check fails."""
    import yaml

    root = _knowledge(tmp_path)
    cfg = _cfg(tmp_path, [FIELD_RULE])
    both = f"---\nuid: {UID}\nemails: [alex@example.org]\n---\n"
    for vault in ("vault_a", "vault_b"):
        _write_record(root, vault, f"{UID}.md", both)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    # Machine-local folders sit beside the store root, not inside it (LocalRefusal).
    local = tmp_path.with_name(tmp_path.name + "-local")
    monkeypatch.setenv("HOME", str(local / "home"))
    results = doctor.run_checks(
        _detached(root),
        cache_dir=local / "cache",
        claude_config_dir=local / "claude",
        home=local / "home",
        fetch=False,
    )
    by_name = {r.name: r for r in results}
    assert by_name["multi_target_divergence"].status == "fail"
    assert "leftover copy(ies)" in by_name["multi_target_divergence"].detail
    assert len(by_name) == len(results)


# --- status ------------------------------------------------------------------------------


def test_status_names_the_destination_per_rule_and_one_inside_git(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    (tmp_path / "gitrepo" / ".git").mkdir(parents=True)
    cfg = _cfg(
        tmp_path,
        [
            {**FIELD_RULE, "to": ["vault_git"]},
            {"page_type": "diary", "to": ["vault_b"]},
            {"sensitivity_class": "secret", "to": []},
        ],
    )
    rows = route_target_summary(cfg, root)
    assert [r["destination"] for r in rows] == ["vault_git", "vault_b", None]
    assert [r["in_git"] for r in rows] == [True, False, False]
    info = status(_store(root))
    info["storage_routes"] = rows
    text = format_status(info)
    assert "storage.routes[0] (person): vault_git" in text
    assert "storage.routes[1] (diary): vault_b" in text
    assert "storage.routes[2] (secret): discarded" in text
    assert "'vault_git' is inside a git repository" in text
    assert text.count("is inside a git repository") == 1


# --- a route that cannot be read never reads as "no rule" ---------------------------------

_NOTE = "---\ntype: person\nname: Alex\nemails: [alex@example.org]\n---\nbody\n"


def test_the_intake_screen_refuses_a_multi_destination_field_rule(tmp_path: Path) -> None:
    from athenaeum.storage import screen_note_for_intake

    cfg = _cfg(tmp_path, [FIELD_RULE])
    with pytest.raises(SensitivityRoutingError, match="one destination"):
        screen_note_for_intake(_NOTE, raw_ref="raw:x.md", config=cfg, knowledge_root=tmp_path)
    assert not (tmp_path / "vault_a").exists() and not (tmp_path / "vault_b").exists()


def test_the_compile_read_screen_refuses_a_multi_destination_config(tmp_path: Path) -> None:
    from athenaeum.models import RawFile
    from athenaeum.storage.value_routing import screen_raw_for_read

    path = tmp_path / "x.md"
    path.write_text(_NOTE, encoding="utf-8")
    raw = RawFile(path=path, source="src", timestamp="", uuid8="", reader=reader_over(tmp_path))
    with pytest.raises(SensitivityRoutingError, match="one destination"):
        screen_raw_for_read(raw, config=_cfg(tmp_path, [FIELD_RULE]), knowledge_root=tmp_path)


def test_remember_refuses_a_multi_destination_config_and_writes_nothing(tmp_path: Path) -> None:
    from athenaeum.init import init_knowledge_dir
    from athenaeum.remember import remember_write

    kb = init_knowledge_dir(tmp_path / "kb")
    cfg = _cfg(tmp_path, [FIELD_RULE])
    before = sorted(p for p in (kb / "raw").rglob("*") if p.is_file())
    result = remember_write(
        facade_for(kb, cfg), _NOTE, "sessions", sources="user-stated:test",
        config=cfg,
    )  # fmt: skip
    assert not result.startswith("Saved to") and "one destination" in result
    assert "alex@example.org" not in result
    assert sorted(p for p in (kb / "raw").rglob("*") if p.is_file()) == before


def test_a_failed_vault_write_names_the_destination_and_never_the_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.storage.value_routing as sr
    from athenaeum.storage.value_routing import _route_one

    cfg = _cfg(tmp_path, [{"sensitivity_class": "secret", "to": ["vault_a"]}])

    def boom(path: Path, text: str) -> None:
        raise OSError("disk said hunter2")

    monkeypatch.setattr(sr, "atomic_write_text", boom)
    with pytest.raises(SensitivityRoutingError) as err:
        _route_one(
            raw_ref="raw/a.md", sensitivity_class="secret", start=0, end=7, value="hunter2",
            config=cfg, knowledge_root=tmp_path,
        )  # fmt: skip
    text = str(err.value)
    assert "vault_a" in text and "raw/a.md" in text and "OSError" in text
    assert "hunter2" not in text


def test_status_says_why_the_routes_are_missing_on_an_old_config(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    (root / "athenaeum.yaml").write_text(
        __import__("yaml").safe_dump(_cfg(tmp_path, [FIELD_RULE])), encoding="utf-8"
    )
    info = status(_store(root))
    assert info["storage_routes"] == []
    assert "one destination" in (info["storage_routes_error"] or "")
    assert "not read" in format_status(info)


def test_doctor_counts_records_it_cannot_read(tmp_path: Path) -> None:
    """athenaeum#4508: a record passed over must not go unsaid."""
    root = _knowledge(tmp_path)
    cfg = _cfg(tmp_path, [FIELD_RULE])
    _write_record(root, "vault_a", f"{UID}.md", f"---\nuid: {UID}\n---\n")
    (root / "vault_b").mkdir()
    (root / "vault_b" / "binary.md").write_bytes(b"\xff\xfe")
    _write_record(root, "vault_b", "broken.md", "---\nemails: [alex@example.org\n---\n")
    result = doctor.check_multi_target_divergence(cfg, _detached(root))
    assert "2 record(s) could not be read" in result.detail and "vault_b: 2" in result.detail
    assert "binary.md" not in result.detail and "broken.md" not in result.detail
    assert "alex@example.org" not in result.detail
