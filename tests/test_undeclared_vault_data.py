# SPDX-License-Identifier: Apache-2.0
"""Removing the built-in private field list, and the guard for installations that relied on it.

athenaeum#3170. Nothing is private unless the operator declares it: a class
mapped to a location outside the corpus no longer gets the four contact fields
(``pii``) or every field on its records (any other class) for free. An
installation that relied on either is refused before it writes, a sensitive
read raises a typed error, and the refusal prints the ``storage.routes``
entries that reproduce the previous behaviour.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import warnings
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import pii, storage
from athenaeum.cli import main
from athenaeum.doctor import check_undeclared_vault_data
from athenaeum.mcp_server import UNDECLARED_VAULT_NOTICE_KEY, _with_undeclared_vault_notice
from athenaeum.schemas import validate_wiki_meta
from athenaeum.storage import (
    UndeclaredMapping,
    content_reader_for,
    facade_for,
    off_page_fields,
    require_declared_for_sensitive_read,
    route_for,
    undeclared_vault_mappings,
)
from athenaeum.storage_status import build_status
from athenaeum.vault_declaration import (
    UncoveredField,
    covering_routes,
    previous_field_list,
    refusal_message,
    require_declared_vault_data,
    scan_undeclared_fields,
    suggested_routes,
    suggested_routes_text,
)

OLD_PII_CONFIG: dict[str, Any] = {"storage": {"mapping": {"pii": "excluded"}}}

VENDOR_ADAPTER = {
    "backing_store": "markdown",
    "surface_root": "vendor-vault",
    "sensitive": True,
    "corpus_policy": {"embedded": False, "recallable": False, "merge_eligible": False},
}

PERSON_PAGE = "---\nuid: person-ann\nname: Ann Example\ntype: person\n---\n\nNotes about Ann.\n"
PII_RECORD = (
    "---\nuid: person-ann\npii: true\nname: Ann Example\nemails:\n- ann@example.org\n"
    "- ann.alt@example.org\nphones:\n- +1-555-0100\nformer_emails:\n- old@example.org\n"
    "notes_field: kept\n---\n\nArchival data.\n"
)

#: What the previous release (develop before athenaeum#3170) returned for the
#: fixture below under ``storage.mapping: {pii: excluded}``, captured by running
#: that release's code. The pasted suggestion must reproduce it exactly.
PREVIOUS_RELEASE_READ = {
    True: (
        [
            ("emails", ["ann@example.org", "ann.alt@example.org"]),
            ("phones", ["+1-555-0100"]),
            ("former_emails", ["old@example.org"]),
        ],
        [],
    ),
    False: ([], [("emails", 2), ("phones", 1), ("former_emails", 1)]),
}
PREVIOUS_RELEASE_ROUTES = {
    "emails": ("excluded",),
    "phones": ("excluded",),
    "former_emails": ("excluded",),
    "alt_emails": ("excluded",),
    "name": (),
    "notes_field": (),
}


def _undeclared_error() -> type[Exception]:
    """The error class as the live ``athenaeum.storage`` defines it.

    Resolved at call time: another test module reloads ``athenaeum.storage``,
    which would leave a class imported at the top of this file stale.
    """
    return importlib.import_module("athenaeum.storage").UndeclaredVaultDataError


def _write_config(root: Path, config: dict[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")


def _fixture(root: Path, config: dict[str, Any] = OLD_PII_CONFIG) -> Path:
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    (root / "raw").mkdir(parents=True, exist_ok=True)
    (root / "wiki" / "person-ann.md").write_text(PERSON_PAGE, encoding="utf-8")
    (root / "excluded").mkdir(parents=True, exist_ok=True)
    (root / "excluded" / "ann.md").write_text(PII_RECORD, encoding="utf-8")
    _write_config(root, config)
    return root


def _store(root: Path, config: dict[str, Any] = OLD_PII_CONFIG) -> Any:
    """The store over the knowledge root *root*, opened with *config* (athenaeum#3919)."""
    return facade_for(root, config)


def _snapshot(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _pasted(config: dict[str, Any], text: str) -> dict[str, Any]:
    """Paste the printed YAML into *config* the way an operator would: append the routes."""
    printed = yaml.safe_load(text)
    merged = json.loads(json.dumps(config))
    storage = merged.setdefault("storage", {})
    storage["routes"] = list(storage.get("routes") or []) + printed["storage"]["routes"]
    return merged


def _read(root: Path, config: dict[str, Any], include: bool) -> tuple[list, list]:
    surface = storage.surface_class_for_page_class("person", config)
    read = pii.read_entity(
        _store(root, config), config, "person-ann", surface_class=surface, include_excluded=include,
        reader=content_reader_for(root, config)
    )
    assert read is not None
    return (
        [(name, list(values)) for name, values in read.contact.items()],
        [(m.field, m.value_count) for m in read.redactions],
    )


class TestNoBuiltInList:
    def test_pii_class_without_a_declaration_has_no_fields(self) -> None:
        assert (
            storage.resolve_excluded_fields(
                "pii", OLD_PII_CONFIG, {"emails": ["a@example.org"]}
            )
            == ()
        )

    def test_unlisted_class_no_longer_takes_every_field(self) -> None:
        assert storage.resolve_excluded_fields("vendor", None, {"account": ["x"], "uid": "v"}) == ()

    def test_only_declared_fields_are_routed(self) -> None:
        config = {
            "storage": {
                "mapping": {"pii": "excluded"},
                "routes": [{"page_type": "person", "fields": ["phones"], "to": ["excluded"]}],
            }
        }
        surface = storage.surface_class_for_page_class("person", config)
        assert storage.resolve_excluded_fields(surface, config, None) == ("phones",)
        assert route_for("person", "emails", config=config).targets == ()
        assert route_for("person", "phones", config=config).targets == ("excluded",)


class TestConfigurationHalf:
    def test_mapping_with_no_rule_is_undeclared(self) -> None:
        assert undeclared_vault_mappings(OLD_PII_CONFIG) == (UndeclaredMapping("pii", "excluded"),)

    def test_route_naming_the_location_declares_it(self) -> None:
        config = {
            "storage": {
                "mapping": {"pii": "excluded"},
                "routes": [{"page_type": "person", "fields": ["emails"], "to": ["excluded"]}],
            }
        }
        assert undeclared_vault_mappings(config) == ()

    @pytest.mark.parametrize(
        "config",
        [None, {}, {"storage": {}}, {"storage": {"mapping": {"pii": "wiki-markdown-embedded"}}}],
    )
    def test_no_location_outside_the_corpus_is_unaffected(self, config: Any) -> None:
        assert undeclared_vault_mappings(config) == ()
        require_declared_for_sensitive_read(config)

    def test_needs_no_file_access(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(*_a: Any, **_k: Any) -> Any:
            raise AssertionError("the configuration half read a file")

        monkeypatch.setattr(Path, "read_text", boom)
        monkeypatch.setattr(Path, "rglob", boom)
        assert undeclared_vault_mappings(OLD_PII_CONFIG)


class TestSensitiveReadRaises:
    def test_read_entity_with_sensitive_values_raises(self, tmp_path: Path) -> None:
        root = _fixture(tmp_path)
        with pytest.raises(_undeclared_error()) as info:
            pii.read_entity(
                _store(root), OLD_PII_CONFIG, "person-ann", surface_class="pii",
                include_excluded=True,
                reader=content_reader_for(root, OLD_PII_CONFIG)
            )
        assert [(m.surface_class, m.location) for m in info.value.mappings] == [
            ("pii", "excluded")
        ]
        assert "--suggest-routes" in str(info.value)

    def test_read_entities_and_assemble_raise(self, tmp_path: Path) -> None:
        root = _fixture(tmp_path)
        with pytest.raises(_undeclared_error()):
            list(
                pii.read_entities(
                    _store(root), OLD_PII_CONFIG, ["person-ann"],
                    surface_class="pii", include_excluded=True,
                    reader=content_reader_for(root, OLD_PII_CONFIG)
                )
            )
        with pytest.raises(_undeclared_error()):
            pii.assemble_excluded_read(
                root / "wiki" / "person-ann.md",
                {"uid": "person-ann"},
                {"uid": "person-ann", "emails": ["ann@example.org"]},
                surface_class="pii",
                config=OLD_PII_CONFIG,
                include_excluded=True,
            )

    def test_redacted_read_reports_no_field_it_cannot_account_for(self, tmp_path: Path) -> None:
        root = _fixture(tmp_path)
        read = pii.read_entity(
            _store(root), OLD_PII_CONFIG, "person-ann", surface_class="pii",
            reader=content_reader_for(root, OLD_PII_CONFIG))
        assert read is not None
        assert read.redactions == ()
        assert read.contact == {}

    def test_cli_prints_the_typed_error_as_a_refusal(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = _fixture(tmp_path)
        code = main(
            [
                "entity",
                "--uid",
                "person-ann",
                "--class",
                "person",
                "--path",
                str(root),
                "--include-sensitive",
            ]
        )
        assert code == 2
        assert "undeclared vault data" in capsys.readouterr().err


#: Each writing command named by the issue, as argv after the knowledge root.
WRITING_COMMANDS = [
    pytest.param(lambda r: ["run", "--knowledge-root", r], id="librarian-run"),
    pytest.param(lambda r: ["ingest-answers", "--path", r], id="ingest-answers"),
    pytest.param(
        lambda r: ["repair", "--bounce-fold", "--apply", "--knowledge-root", r], id="bounce-fold"
    ),
    pytest.param(
        lambda r: ["repair", "--contact-records", "--apply", "--knowledge-root", r],
        id="contact-records",
    ),
    pytest.param(
        lambda r: ["storage", "migrate-pii", "--all", "--apply", "--path", r],
        id="migrate-pii-bulk",
    ),
    pytest.param(
        lambda r: [
            "storage",
            "migrate-pii",
            "--page",
            str(Path(r) / "wiki" / "person-ann.md"),
            "--apply",
            "--path",
            r,
        ],
        id="migrate-pii-single",
    ),
]


class TestWritersRefuse:
    @pytest.mark.parametrize("argv", WRITING_COMMANDS)
    def test_refuses_and_writes_nothing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: Any
    ) -> None:
        root = _fixture(tmp_path / "kb")
        before = _snapshot(root)
        code = main(argv(str(root)))
        err = capsys.readouterr().err
        assert code != 0
        assert "Undeclared vault data" in err
        assert "page_type: person" in err
        assert _snapshot(root) == before

    def test_librarian_run_refuses_at_load(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum.librarian import run

        root = _fixture(tmp_path / "kb")
        before = _snapshot(root)
        assert run(facade_for(root)) == 1
        assert _snapshot(root) == before
        assert "fields: [emails, phones, former_emails, alt_emails]" in capsys.readouterr().err

    def test_declared_installation_is_not_refused(self, tmp_path: Path) -> None:
        config = {
            "storage": {
                "mapping": {"pii": "excluded"},
                "routes": [{"page_type": "person", "fields": ["emails"], "to": ["excluded"]}],
            }
        }
        require_declared_vault_data(config, _store(tmp_path, config))


class TestRefusalMessage:
    def test_prints_the_contact_fields_for_pii(self, tmp_path: Path) -> None:
        message = refusal_message(OLD_PII_CONFIG, _store(tmp_path))
        assert "storage.mapping.pii -> excluded" in message
        routes = suggested_routes(OLD_PII_CONFIG, _store(tmp_path))
        assert suggested_routes_text(routes) in message
        assert "fields: [emails, phones, former_emails, alt_emails]" in message

    def test_says_how_to_choose_otherwise(self, tmp_path: Path) -> None:
        message = refusal_message(OLD_PII_CONFIG, _store(tmp_path))
        assert "delete a field from a printed rule to keep it on the page" in message
        assert "to: []" in message
        assert "does not edit athenaeum.yaml" in message

    def test_other_class_takes_the_field_names_on_its_records(self, tmp_path: Path) -> None:
        config = {
            "storage": {
                "mapping": {"vendor": "vendor-vault"},
                "adapters": {"vendor-vault": VENDOR_ADAPTER},
            }
        }
        vault = tmp_path / "vendor-vault"
        vault.mkdir()
        (vault / "a.md").write_text(
            "---\nuid: v1\ntype: vendor\naccount: [A-1]\niban: X\n---\n", encoding="utf-8"
        )
        (vault / "b.md").write_text("---\nuid: v2\nsort_code: '00'\n---\n", encoding="utf-8")
        fields = previous_field_list("vendor", config, _store(tmp_path, config))
        assert fields == ("account", "iban", "sort_code")
        routes = suggested_routes(config, _store(tmp_path, config))
        # A whole-page rule keeps the pages where they were; the field rule keeps
        # the read of the vault's record fields.
        assert [(r.page_type, r.fields, r.location, r.replaces) for r in routes] == [
            ("vendor", None, "vendor-vault", ("storage.mapping.vendor",)),
            (
                "vendor",
                ("account", "iban", "sort_code"),
                "vendor-vault",
                ("storage.mapping.vendor",),
            ),
        ]
        assert "remove these keys, which the rules replace: storage.mapping.vendor" in (
            refusal_message(config, _store(tmp_path, config))
        )
        # The printed rules are a valid configuration once the mapping is removed.
        pasted = _pasted(config, suggested_routes_text(routes))
        del pasted["storage"]["mapping"]["vendor"]
        assert undeclared_vault_mappings(pasted) == ()
        assert storage.resolve_excluded_fields(
            storage.surface_class_for_page_class("vendor", pasted), pasted, None
        ) == ("account", "iban", "sort_code")
        assert route_for("vendor", config=pasted).targets == ("vendor-vault",)

    def test_whole_page_mapping_inside_the_wiki_gets_a_whole_page_rule(
        self, tmp_path: Path
    ) -> None:
        unembedded = dict(VENDOR_ADAPTER, surface_root="wiki", sensitive=False)
        config = {
            "storage": {"mapping": {"note": "notes-off"}, "adapters": {"notes-off": unembedded}}
        }
        (tmp_path / "wiki").mkdir()
        (tmp_path / "wiki" / "n.md").write_text(
            "---\nuid: n\ntype: note\nname: N\n---\n", encoding="utf-8"
        )
        (route,) = suggested_routes(config, _store(tmp_path, config))
        assert (route.page_type, route.fields, route.location) == ("note", None, "notes-off")
        # Pages in the wiki tree are pages, not records: the scan leaves them alone.
        assert scan_undeclared_fields(config, _store(tmp_path, config)) == ()


class TestPastingReproducesThePreviousRelease:
    def test_reads_and_writes_are_byte_identical(self, tmp_path: Path) -> None:
        root = _fixture(tmp_path)
        pasted = _pasted(
            OLD_PII_CONFIG,
            suggested_routes_text(suggested_routes(OLD_PII_CONFIG, _store(root))),
        )
        assert undeclared_vault_mappings(pasted) == ()
        for include in (True, False):
            assert _read(root, pasted, include) == PREVIOUS_RELEASE_READ[include]
        for field, targets in PREVIOUS_RELEASE_ROUTES.items():
            assert route_for("person", field, config=pasted).targets == targets
        # Writers resolve the same record location as before.
        assert pii.contacts_surface_root(_store(root, pasted), pasted) == root / "excluded"
        assert (
            pii.excluded_surface_root(
                storage.surface_class_for_page_class("person", pasted), _store(root, pasted), pasted
            )
            == root / "excluded"
        )

    def test_a_bounce_mark_writes_the_same_bytes(self, tmp_path: Path) -> None:
        """A contact write after pasting lands the same bytes as one under the old config."""
        old_root = _fixture(tmp_path / "old")
        new_root = _fixture(tmp_path / "new")
        pasted = _pasted(
            OLD_PII_CONFIG,
            suggested_routes_text(suggested_routes(OLD_PII_CONFIG, _store(new_root))),
        )
        from athenaeum.store_decisions import open_store_scope

        for root, config in ((old_root, OLD_PII_CONFIG), (new_root, pasted)):
            # A contact write is store content: under the store (athenaeum#3646).
            with open_store_scope(root, config):
                pii.mark_bounced(
                    pii.contacts_surface_root(_store(root, config), config),
                    "ann@example.org",
                    diagnostic="550 5.1.1 user unknown",
                    observed_at="2026-11-27",
                    source="script:test",
                )
        old_bytes = (old_root / "excluded" / "ann.md").read_bytes()
        assert (new_root / "excluded" / "ann.md").read_bytes() == old_bytes


class TestReporting:
    def test_record_scan_lists_uncovered_fields_without_values(self, tmp_path: Path) -> None:
        root = _fixture(tmp_path)
        rows = {
            (u.location, u.field): u.records
            for u in scan_undeclared_fields(OLD_PII_CONFIG, _store(root))
        }
        assert rows == {
            ("excluded", "emails"): 1,
            ("excluded", "phones"): 1,
            ("excluded", "former_emails"): 1,
            ("excluded", "name"): 1,
            ("excluded", "notes_field"): 1,
        }

    def test_record_scan_honours_rules(self, tmp_path: Path) -> None:
        root = _fixture(tmp_path)
        pasted = _pasted(
            OLD_PII_CONFIG,
            suggested_routes_text(suggested_routes(OLD_PII_CONFIG, _store(root))),
        )
        fields = {u.field for u in scan_undeclared_fields(pasted, _store(root, pasted))}
        assert fields == {"name", "notes_field"}

    def test_scan_finds_records_with_no_mapping(self, tmp_path: Path) -> None:
        (tmp_path / "excluded").mkdir()
        (tmp_path / "excluded" / "x.md").write_text(
            "---\nuid: x\nsecret: s\n---\n", encoding="utf-8"
        )
        found = scan_undeclared_fields({}, _store(tmp_path, {}))
        assert [(u.location, u.field) for u in found] == [("excluded", "secret")]

    def test_doctor_reports(self, tmp_path: Path) -> None:
        root = _fixture(tmp_path)
        result = check_undeclared_vault_data(OLD_PII_CONFIG, _store(root))
        assert result.status == "fail"
        assert "storage.mapping.pii -> excluded" in result.detail
        assert "ann@example.org" not in result.detail
        assert "--suggest-routes" in (result.fix or "")

    @pytest.mark.usefixtures("cron_host")
    def test_doctor_command_flags_it_without_touching_data(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#3431: `athenaeum doctor` shows the problem before the first scheduled run.

        It reports and exits non-zero; it never refuses to start or writes anything.
        """
        from athenaeum import doctor

        monkeypatch.setattr(doctor, "_default_fetch", lambda *a, **k: None)
        root = _fixture(tmp_path / "kb")
        before = _snapshot(root)
        rc = main(
            [
                "doctor",
                "--path",
                str(root),
                "--cache-dir",
                str(tmp_path / "cache"),
                "--claude-config-dir",
                str(tmp_path / "claude"),
                "--home",
                str(tmp_path / "home"),
            ]
        )
        out = capsys.readouterr().out
        assert "[FAIL] undeclared_vault_data" in out
        assert "--suggest-routes" in out
        assert "ann@example.org" not in out
        assert rc == 1
        assert _snapshot(root) == before

    def test_doctor_ok_when_nothing_is_outside_the_corpus(self, tmp_path: Path) -> None:
        assert check_undeclared_vault_data({}, _store(tmp_path, {})).status == "ok"

    def test_storage_status_reports_and_suggests(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = _fixture(tmp_path)
        before = _snapshot(root)
        assert main(["storage", "status", "--path", str(root)]) == 0
        captured = capsys.readouterr()
        assert "storage.mapping.pii -> excluded: no rule" in captured.out
        assert "Undeclared vault data" in captured.err
        assert main(["storage", "status", "--path", str(root), "--suggest-routes"]) == 0
        out = capsys.readouterr().out
        routes = suggested_routes(OLD_PII_CONFIG, _store(root))
        assert suggested_routes_text(routes) in out
        assert "excluded: notes_field (1 record(s))" in out
        assert "ann@example.org" not in out
        assert _snapshot(root) == before

    def test_storage_status_unaffected_install_sees_no_message(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "wiki").mkdir()
        assert main(["storage", "status", "--path", str(tmp_path)]) == 0
        captured = capsys.readouterr()
        assert "ndeclared vault data:\n  (none)" in captured.out
        assert "Undeclared" not in captured.err
        status = build_status({}, _store(tmp_path, {}))
        assert status["undeclared"]["undeclared"] is False

    def test_recall_notice(self) -> None:
        assert _with_undeclared_vault_notice("hits", {}) == "hits"
        assert "_Notice: undeclared vault data" in _with_undeclared_vault_notice(
            "hits", OLD_PII_CONFIG
        )
        payload = json.loads(_with_undeclared_vault_notice('{"a": 1}', OLD_PII_CONFIG))
        assert UNDECLARED_VAULT_NOTICE_KEY in payload

    def test_cli_recall_keeps_running_and_warns(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = _fixture(tmp_path)
        main(["recall", "Ann", "--path", str(root), "--backend", "fts5"])
        assert "warning: undeclared vault data" in capsys.readouterr().err


DECLARED: dict[str, Any] = {
    "storage": {
        "mapping": {"pii": "excluded"},
        "routes": [
            {
                "page_type": "person",
                "fields": ["emails", "phones", "former_emails", "alt_emails"],
                "to": ["excluded"],
            }
        ],
    }
}


def _suggest(root: Path, capsys: pytest.CaptureFixture[str]) -> str:
    capsys.readouterr()
    assert main(["storage", "status", "--path", str(root), "--suggest-routes"]) == 0
    return capsys.readouterr().out


class TestAWarningCanBeCleared:
    """athenaeum#4481: every field doctor warns about has an entry, or a reason and a way out."""

    def _root(self, tmp_path: Path, record: str, config: dict[str, Any] = DECLARED) -> Path:
        root = _fixture(tmp_path, config)
        (root / "excluded" / "ann.md").write_text(record, encoding="utf-8")
        return root

    def test_the_printed_entry_clears_it(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = self._root(tmp_path, "---\nuid: person-ann\npii: true\nnotes_field: kept\n---\n")
        result = check_undeclared_vault_data(DECLARED, _store(root, DECLARED))
        assert result.status == "warn"
        assert "excluded: field notes_field on 1 record(s) has no rule" in result.detail
        assert result.fix and "--suggest-routes" in result.fix and "no entry" not in result.fix
        out = _suggest(root, capsys)
        assert "(none)" not in out and "kept\n" not in out
        report = build_status(DECLARED, _store(root, DECLARED))["undeclared"]
        assert report["covering_routes_text"] in out
        pasted = _pasted(DECLARED, report["covering_routes_text"])
        assert check_undeclared_vault_data(pasted, _store(root, pasted)).status == "ok"

    def test_a_field_with_no_entry_says_why_and_what_to_do(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = self._root(tmp_path, "---\nuid: person-ann\npii: true\nname: Ann Example\n---\n")
        result = check_undeclared_vault_data(DECLARED, _store(root, DECLARED))
        assert result.status == "warn"
        fix = result.fix or ""
        assert "excluded: field name: it belongs on the page" in fix
        assert "delete the field from those records" in fix
        assert "--suggest-routes" not in fix  # nothing is printed to add
        out = _suggest(root, capsys)
        assert "entries to add: (none)" in out
        assert "excluded: name: it belongs on the page" in out
        assert "Ann Example" not in out + fix + result.detail

    @pytest.mark.parametrize(
        ("field", "page_types", "extra", "why"),
        [
            ("no", (), [], "needs quoting"),
            ("a, b", (), [], "needs quoting"),
            ("access", (), [], "belongs on the page"),
            ("iban", ("vendor",), [], "the records are of type vendor"),
            (
                "iban",
                (),
                [{"page_type": "company", "fields": ["tax_id"], "to": ["excluded"]}],
                "field rules for company, person",
            ),
            (
                "iban",
                (),
                [{"page_type": "person", "fields": ["iban"], "to": []}],
                "another setting already places it",
            ),
        ],
    )
    def test_no_entry_is_guessed(
        self, field: str, page_types: tuple[str, ...], extra: list[Any], why: str
    ) -> None:
        config = json.loads(json.dumps(DECLARED))
        config["storage"]["routes"] += extra
        item = UncoveredField("excluded", field, 1, page_types)
        routes, (left,) = covering_routes(config, (item,))
        assert routes == ()
        assert why in left.reason
        assert "delete the field from those records" in left.reason

    def test_a_location_no_field_rule_names(self) -> None:
        routes, (left,) = covering_routes({}, (UncoveredField("excluded", "secret", 1),))
        assert routes == ()
        assert "no page type has a field rule to that location" in left.reason
        assert "- {page_type: <type>, fields: [secret], to: [excluded]}" in left.reason

    def test_a_mapping_without_a_rule_reads_as_before(self, tmp_path: Path) -> None:
        result = check_undeclared_vault_data(OLD_PII_CONFIG, _store(_fixture(tmp_path)))
        assert result.status == "fail"
        assert result.detail == (
            "undeclared vault data: storage.mapping.pii -> excluded has no rule; "
            "excluded: field emails on 1 record(s) has no rule; "
            "excluded: field former_emails on 1 record(s) has no rule; "
            "excluded: field name on 1 record(s) has no rule; "
            "excluded: field notes_field on 1 record(s) has no rule; "
            "excluded: field phones on 1 record(s) has no rule"
        )
        assert result.fix == (
            "run `athenaeum storage status --suggest-routes` and add the printed "
            "storage.routes entries"
        )


class TestInlineContactLint:
    META = {"uid": "person-ann", "type": "person", "name": "Ann", "emails": ["ann@example.org"]}

    def test_warns_when_a_rule_routes_the_field(self) -> None:
        config = {
            "storage": {
                "routes": [{"page_type": "person", "fields": ["emails"], "to": ["excluded"]}]
            }
        }
        with pytest.warns(UserWarning, match="inline contact data"):
            validate_wiki_meta(dict(self.META), off_page=off_page_fields(config))

    @pytest.mark.parametrize("config", [None, {}, OLD_PII_CONFIG])
    def test_silent_without_a_rule(self, config: Any) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            validate_wiki_meta(dict(self.META), off_page=off_page_fields(config))

    def test_silent_when_routed_but_no_value_on_the_page(self) -> None:
        config = {
            "storage": {
                "routes": [{"page_type": "person", "fields": ["phones"], "to": ["excluded"]}]
            }
        }
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            validate_wiki_meta(dict(self.META), off_page=off_page_fields(config))


@pytest.mark.parametrize(
    "damage", ["broken-frontmatter", "not-text", "closed-file", "closed-folder", "closed-parent"]
)
def test_doctor_is_not_ok_over_vault_data_it_cannot_read(tmp_path: Path, damage: str) -> None:
    """athenaeum#4508: what was not scanned is not known to be declared."""
    root = tmp_path / "kb"
    outside = tmp_path / "outside" / "vault"
    config = {"storage": {"adapters": {"far": {**VENDOR_ADAPTER, "surface_root": str(outside)}}}}
    (root / "wiki").mkdir(parents=True)
    (outside / "sub").mkdir(parents=True)
    record = outside / "sub" / "x.md"
    record.write_text("---\nuid: x\n---\n", encoding="utf-8")
    store = _store(root, config)
    assert check_undeclared_vault_data(config, store).status == "ok"
    closed = None
    if damage == "broken-frontmatter":
        record.write_text("---\nsecret: [ann@example.org\n---\n", encoding="utf-8")
    elif damage == "not-text":
        record.write_bytes(b"\xff\xfe")
    else:
        closed = {"closed-file": record, "closed-folder": record.parent}.get(damage, outside.parent)
        closed.chmod(0)
    try:
        if closed is not None and os.access(closed, os.R_OK):
            pytest.skip("this user can read what has no read permission")
        result = check_undeclared_vault_data(config, store)
    finally:
        if closed is not None:
            closed.chmod(0o755)
    assert result.status == "warn"
    assert "could not be read" in result.detail and "far" in result.detail
    assert "x.md" not in result.detail
    assert "ann@example.org" not in result.detail + (result.fix or "")


@pytest.mark.parametrize("damage", ["not-text", "closed-file", "closed-folder"])
def test_doctor_warns_when_a_mapped_location_cannot_be_read(tmp_path: Path, damage: str) -> None:
    """The route suggestion reads the same records as the scan (athenaeum#4508)."""
    config = {"storage": {"mapping": {"vendor": "excluded"}}}
    root = _fixture(tmp_path, config)
    record = root / "excluded" / "sub" / "x.md"
    record.parent.mkdir()
    record.write_text("---\nuid: x\n---\n", encoding="utf-8")
    store = _store(root, config)
    closed = None
    if damage == "not-text":
        record.write_bytes(b"\xff\xfe")
    else:
        closed = record if damage == "closed-file" else record.parent
        closed.chmod(0)
    try:
        if closed is not None and os.access(closed, os.R_OK):
            pytest.skip("this user can read what has no read permission")
        result = check_undeclared_vault_data(config, store)
    finally:
        if closed is not None:
            closed.chmod(0o755)
    assert result.status == "fail"
    assert "could not be read" in result.detail


def test_doctor_names_the_closed_location_beside_a_readable_one(tmp_path: Path) -> None:
    root = _fixture(tmp_path / "kb", {})
    outside = tmp_path / "outside" / "vault"
    outside.mkdir(parents=True)
    config = {"storage": {"adapters": {"far": {**VENDOR_ADAPTER, "surface_root": str(outside)}}}}
    store = _store(root, config)
    outside.parent.chmod(0)
    try:
        if os.access(outside.parent, os.R_OK):
            pytest.skip("this user can read what has no read permission")
        result = check_undeclared_vault_data(config, store)
    finally:
        outside.parent.chmod(0o755)
    assert "could not be read" in result.detail
    assert "far" in result.detail


def test_doctor_prints_no_record_name_and_no_raw_control_character(tmp_path: Path) -> None:
    config = {"storage": {"adapters": {"far": VENDOR_ADAPTER}}}
    root = tmp_path / "kb"
    (root / "wiki").mkdir(parents=True)
    (root / "vendor-vault").mkdir()
    (root / "vendor-vault" / "record-zeta.md").write_text(
        "---\nsecret: [a\n---\n", encoding="utf-8"
    )
    result = check_undeclared_vault_data(config, _store(root, config))
    assert result.status == "warn" and "far: 1" in result.detail
    assert "record-zeta" not in result.detail


def test_a_file_name_can_neither_forge_a_line_nor_lose_the_report() -> None:
    from athenaeum import doctor

    name = "raw/x\n[OK] all clean\x1b[2J\udce9.md"
    report = doctor.format_report([doctor.CheckResult("r", "warn", name, fix=name)])
    assert "\n[OK]" not in report and "\x1b" not in report
    assert "\\n[OK] all clean" in report
    report.encode("utf-8")
