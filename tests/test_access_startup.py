# SPDX-License-Identifier: Apache-2.0
"""Start-up refusals for shared deployments and the contact-details choice (athenaeum#3304).

A deployment that can admit more than one principal refuses to start without an
``access:`` policy and without an explicit ``access.contact_details`` choice. The
built-in contact-details read policy is gone: ``{protect: <location>}`` routes the
contact class to that vault location, ``readable`` leaves it in place. A
single-user install is not refused; it shows a one-time notice.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum import access
from athenaeum.cli import main
from athenaeum.config import (
    CONTACT_DETAILS_CLASS,
    CONTACT_DETAILS_PROTECT_RULE,
    SensitivityRoutingConfigError,
    resolve_contact_details,
    resolve_sensitivity_routing,
)
from athenaeum.sensitivity import available_classes
from athenaeum.sensitivity_routing import class_read_authorized
from athenaeum.status import format_status, status
from athenaeum.storage import StorageConfigError, available_adapters, route_for_sensitivity_class
from athenaeum.storage.value_routing import _route_values

ISSUER = "https://issuer.example.test/"
RESOURCE = "https://kb.example.test/mcp"
AUTH_YAML = (
    "serve:\n"
    "  auth:\n"
    f"    issuer: {ISSUER}\n"
    f"    resource: {RESOURCE}\n"
    "    allowed_identities: [auth0|someone]\n"
)
AUTH_ARGS = ["--transport", "http"]
CONTACT_TEXT = "Reach Dana Example at dana@example.test or +1 415 555 0134."


class _Server:
    def __init__(self) -> None:
        self.ran = False

    def run(self, *_args: object, **_kwargs: object) -> None:
        self.ran = True
        raise KeyboardInterrupt


def _ks(root: Path) -> Any:
    """The open store over the knowledge root, for ``status`` (it reads its own config)."""
    from athenaeum import storage

    return storage.facade_for(root, {"storage": {"history": "none"}})


@pytest.fixture
def knowledge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    (root / "athenaeum.yaml").write_text("search_backend: keyword\n", encoding="utf-8")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    for name in (
        "ATHENAEUM_AUDIENCE",
        "ATHENAEUM_SENSITIVITY_ROUTING_ENABLED",
        "ATHENAEUM_SERVE_AUTH_ISSUER",
        "ATHENAEUM_SERVE_AUTH_RESOURCE",
        "ATHENAEUM_SERVE_AUTH_ALLOWED_IDENTITIES",
        "ATHENAEUM_SERVE_TRANSPORT",
    ):
        monkeypatch.delenv(name, raising=False)
    return root


@pytest.fixture
def created(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every ``create_server`` call; empty when serve refused before building one."""
    import athenaeum.mcp_server as mcp_mod

    calls: list[dict[str, Any]] = []

    def _fake_create_server(**kwargs: Any) -> _Server:
        calls.append(kwargs)
        return _Server()

    monkeypatch.setattr(mcp_mod, "create_server", _fake_create_server)
    return calls


def _routing_on(choice: Any, pii_rule: bool) -> dict[str, Any]:
    """Routing enabled, optionally with a ``storage.routes`` rule for the contact class."""
    config: dict[str, Any] = {
        "access": {"version": 2, "contact_details": choice},
        "sensitivity": {"routing": {"enabled": True}},
    }
    if pii_rule:
        config["storage"] = {"routes": [{"sensitivity_class": "pii", "to": ["excluded"]}]}
    return config


def _write(root: Path, text: str) -> None:
    (root / "athenaeum.yaml").write_text("search_backend: keyword\n" + text, encoding="utf-8")


def _serve(root: Path, *args: str) -> int:
    return main(["serve", "--path", str(root), *args])


# ---------------------------------------------------------------------------
# Both refusals fire, and name the migration command and the holders
# ---------------------------------------------------------------------------


class TestNoPolicyRefusal:
    def test_authenticated_http_without_a_policy_is_refused(
        self, knowledge: Path, created: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(knowledge, AUTH_YAML)
        assert _serve(knowledge, *AUTH_ARGS) == 1
        err = capsys.readouterr().err
        assert "has no access: policy" in err
        assert f"athenaeum access migrate --path {knowledge}" in err
        assert "it serves HTTP with an auth issuer configured" in err
        assert "the pages that mention them (contact details are not routed)" in err
        assert "reads the configuration, not stored data" in err
        assert created == []

    def test_a_role_audience_without_a_policy_is_refused(
        self, knowledge: Path, created: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _serve(knowledge, "--audience", "staff") == 1
        err = capsys.readouterr().err
        assert "it serves an audience other than the owner" in err
        assert "athenaeum access migrate" in err
        assert created == []

    def test_the_refusal_names_the_location_routing_writes_contact_details_to(
        self, knowledge: Path, created: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(
            knowledge,
            AUTH_YAML
            + "sensitivity:\n  routing:\n    enabled: true\n"
            + "storage:\n  routes:\n    - sensitivity_class: pii\n      to: [excluded]\n",
        )
        assert _serve(knowledge, *AUTH_ARGS) == 1
        assert "written to: location 'excluded'" in capsys.readouterr().err
        assert created == []

    def test_a_principals_only_block_is_not_a_policy(
        self, knowledge: Path, created: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The pre-policy ``access: {principals: ...}`` block carries no version;
        # ``access migrate`` carries it over. It is not a policy, so the refusal
        # is the no-policy one, not a schema error.
        _write(knowledge, AUTH_YAML + "access:\n  principals: principals.yaml\n")
        assert _serve(knowledge, *AUTH_ARGS) == 1
        assert "has no access: policy" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "block",
        [
            "access:\n  grants: []\n",
            "access:\n  principals: principals.yaml\n  grants: []\n",
        ],
    )
    def test_a_versionless_block_with_policy_keys_is_invalid_not_absent(
        self, knowledge: Path, created: list[dict[str, Any]], capsys: pytest.CaptureFixture[str],
        block: str,
    ) -> None:
        # Every other reader (``load_policy``) rejects a block with no ``version``;
        # only the principals-only block predates the schema. Even a stdio install
        # is told, rather than passing as "no policy".
        _write(knowledge, block)
        assert _serve(knowledge) == 1
        err = capsys.readouterr().err
        assert "the access: policy is invalid" in err
        assert "access.version" in err
        assert created == []

    def test_owner_audience_over_http_without_an_issuer_cannot_reach_remote_callers(
        self, knowledge: Path, created: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Why ``--audience owner`` with no issuer is not "shared": serve refuses a
        # non-loopback bind while no issuer is configured, so only the local owner
        # can connect.
        assert (
            _serve(knowledge, "--transport", "http", "--host", "0.0.0.0", "--audience", "owner")
            == 1
        )
        assert "refusing to bind" in capsys.readouterr().err
        assert created == []
        assert (
            access.shared_reasons(
                None, transport="http", authenticated=False, audience_kind="owner"
            )
            == ()
        )

    def test_owner_audience_and_plain_stdio_are_not_shared(self) -> None:
        for kind in ("unset", "owner"):
            reasons = access.shared_reasons(
                None, transport="stdio", authenticated=False, audience_kind=kind
            )
            assert reasons == ()
        # Loopback HTTP with no issuer can only serve the local owner.
        reasons = access.shared_reasons(
            None, transport="http", authenticated=False, audience_kind="unset"
        )
        assert reasons == ()


class TestNoContactDetailsRefusal:
    def test_a_policy_without_a_choice_is_refused(
        self, knowledge: Path, created: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(knowledge, AUTH_YAML + "access:\n  version: 2\n")
        assert _serve(knowledge, *AUTH_ARGS) == 1
        err = capsys.readouterr().err
        assert "makes no contact_details choice" in err
        assert "contact_details: {protect: <location>}" in err
        assert "contact_details: readable" in err
        assert "athenaeum access migrate" in err
        assert "are written to:" in err
        assert created == []

    def test_a_grant_beyond_the_owner_makes_a_stdio_install_shared(
        self, knowledge: Path, created: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(
            knowledge,
            "access:\n  version: 2\n"
            "  stores:\n    team: {scope: shared, location: stores/team}\n"
            "  grants:\n    - {to: everyone, rights: [read], on: team}\n",
        )
        assert _serve(knowledge) == 1
        err = capsys.readouterr().err
        assert "its access: policy grants rights beyond the owner" in err
        assert "makes no contact_details choice" in err

    @pytest.mark.parametrize(
        "choice", ["contact_details: readable", "contact_details: {protect: excluded}"]
    )
    def test_a_policy_with_a_choice_starts(
        self,
        knowledge: Path,
        created: list[dict[str, Any]],
        capsys: pytest.CaptureFixture[str],
        choice: str,
    ) -> None:
        _write(knowledge, AUTH_YAML + f"access:\n  version: 2\n  {choice}\n")
        assert _serve(knowledge, *AUTH_ARGS) == 0
        assert len(created) == 1
        assert "[access] contact details: " in capsys.readouterr().err

    def test_an_invalid_policy_is_refused_with_its_key_path(
        self, knowledge: Path, created: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(knowledge, "access:\n  version: 2\n  contact_details: maybe\n")
        assert _serve(knowledge) == 1
        assert "access.contact_details" in capsys.readouterr().err
        assert created == []


class TestProtectLocationIsChecked:
    @pytest.mark.parametrize(
        ("location", "said"),
        [
            ("nowhere-at-all", "not a known storage location"),
            ("wiki-markdown-embedded", "part of the corpus"),
        ],
    )
    def test_an_unusable_location_is_refused(
        self,
        knowledge: Path,
        created: list[dict[str, Any]],
        capsys: pytest.CaptureFixture[str],
        location: str,
        said: str,
    ) -> None:
        _write(knowledge, f"access:\n  version: 2\n  contact_details: {{protect: {location}}}\n")
        assert _serve(knowledge) == 1
        assert said in capsys.readouterr().err
        assert created == []


# ---------------------------------------------------------------------------
# protect routes contact spans to the vault
# ---------------------------------------------------------------------------


def _protect(location: str = "excluded") -> dict[str, Any]:
    return {"access": {"version": 2, "contact_details": {"protect": location}}}


class TestProtectRoutesContactDetails:
    def test_the_choice_resolves(self) -> None:
        assert resolve_contact_details(None) is None
        assert resolve_contact_details({"access": {"version": 2}}) is None
        assert resolve_contact_details(_protect("vault")) == ("protect", "vault")
        assert resolve_contact_details({"access": {"contact_details": "readable"}}) == (
            "readable",
            None,
        )
        with pytest.raises(SensitivityRoutingConfigError):
            resolve_contact_details({"access": {"contact_details": {"protect": ""}}})

    def test_the_contact_class_is_routed_to_the_location(self) -> None:
        decision = route_for_sensitivity_class(CONTACT_DETAILS_CLASS, _protect())
        assert decision is not None
        assert decision.targets == ("excluded",)
        assert decision.rule == CONTACT_DETAILS_PROTECT_RULE
        assert decision.sensitive is True

    def test_protect_and_a_storage_routes_rule_for_one_class_may_not_disagree(self) -> None:
        # Two settings placing the contact class apart are refused (athenaeum#3526);
        # protect used to win silently over the discard rule.
        config = {
            **_protect(),
            "storage": {"routes": [{"sensitivity_class": "pii", "to": []}]},
        }
        with pytest.raises(StorageConfigError, match="Nothing was moved"):
            route_for_sensitivity_class(CONTACT_DETAILS_CLASS, config)

    def test_protect_with_a_storage_routes_rule_at_the_same_location_loads(self) -> None:
        config = {
            **_protect(),
            "storage": {"routes": [{"sensitivity_class": "pii", "to": ["excluded"]}]},
        }
        decision = route_for_sensitivity_class(CONTACT_DETAILS_CLASS, config)
        assert decision is not None and decision.targets == ("excluded",)
        assert decision.rule == CONTACT_DETAILS_PROTECT_RULE

    def test_an_unknown_location_fails_closed(self) -> None:
        with pytest.raises(StorageConfigError):
            route_for_sensitivity_class(CONTACT_DETAILS_CLASS, _protect("missing"))

    def test_protect_switches_routing_on_for_the_contact_class_only(self) -> None:
        config = {
            **_protect(),
            "sensitivity": {"classes": {"secret": {"read_policy": {"access": "personal"}}}},
        }
        routing = resolve_sensitivity_routing(config)
        assert routing["enabled"] is True
        assert routing["classes"][CONTACT_DETAILS_CLASS] == {"action": "route"}
        assert routing["classes"]["secret"] == {"action": "off"}

    def test_readable_routes_nothing(self) -> None:
        config = {"access": {"version": 2, "contact_details": "readable"}}
        assert resolve_sensitivity_routing(config)["enabled"] is False
        assert route_for_sensitivity_class(CONTACT_DETAILS_CLASS, config) is None

    @pytest.mark.parametrize("rule", [False, True], ids=["no-rule", "pii-rule"])
    def test_readable_overrides_routing_enabled(self, tmp_path: Path, rule: bool) -> None:
        config = _routing_on("readable", rule)
        routing = resolve_sensitivity_routing(config)
        assert routing["enabled"] is True
        assert routing["classes"][CONTACT_DETAILS_CLASS] == {"action": "off"}
        text = _route_values(
            raw_ref="raw/note.md",
            text=CONTACT_TEXT,
            frontmatter=None,
            config=config,
            knowledge_root=tmp_path,
        )
        assert text == CONTACT_TEXT
        assert not (tmp_path / "sensitivity").exists()
        assert access.contact_span_holders(config) == (
            "the pages that mention them (contact details are not routed)",
        )

    @pytest.mark.parametrize("rule", [False, True], ids=["no-rule", "pii-rule"])
    def test_protect_overrides_routing_enabled(self, tmp_path: Path, rule: bool) -> None:
        config = _routing_on({"protect": "excluded"}, rule)
        assert resolve_sensitivity_routing(config)["classes"][CONTACT_DETAILS_CLASS] == {
            "action": "route"
        }
        text = _route_values(
            raw_ref="raw/note.md",
            text=CONTACT_TEXT,
            frontmatter=None,
            config=config,
            knowledge_root=tmp_path,
        )
        assert "dana@example.test" not in text
        assert access.contact_span_holders(config) == ("location 'excluded'",)

    def test_readable_wins_over_an_explicit_route_action(self) -> None:
        config = _routing_on("readable", False)
        config["sensitivity"]["routing"]["classes"] = {CONTACT_DETAILS_CLASS: {"action": "route"}}
        routing = resolve_sensitivity_routing(config)
        assert routing["classes"][CONTACT_DETAILS_CLASS] == {"action": "off"}

    def test_contact_spans_land_in_the_vault(self, tmp_path: Path) -> None:
        config = _protect()
        redacted = _route_values(
            raw_ref="raw/note.md",
            text=CONTACT_TEXT,
            frontmatter=None,
            config=config,
            knowledge_root=tmp_path,
        )
        assert "dana@example.test" not in redacted
        assert "[sensitive:pii:" in redacted
        vault = (
            available_adapters(config)["excluded"].resolve_root(tmp_path) / "sensitivity" / "pii"
        )
        records = [p for p in vault.rglob("*") if p.is_file()]
        assert records, "no vault record was written"
        assert any("dana@example.test" in p.read_text(encoding="utf-8") for p in records)


# ---------------------------------------------------------------------------
# Single-user upgrade: one notice, no read result changes
# ---------------------------------------------------------------------------


class TestSingleUserUpgrade:
    def test_the_builtin_class_has_no_read_policy(self) -> None:
        assert available_classes(None)[CONTACT_DETAILS_CLASS].read_policy is None

    def test_stdio_shows_the_notice_once(
        self, knowledge: Path, created: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _serve(knowledge) == 0
        first = capsys.readouterr().err
        assert access.CONTACT_NOTICE in first
        assert _serve(knowledge) == 0
        second = capsys.readouterr().err
        assert access.CONTACT_NOTICE not in second
        assert "refusing" not in first + second
        assert len(created) == 2

    def test_the_notice_changes_nothing_the_server_is_built_with(
        self, knowledge: Path, created: list[dict[str, Any]]
    ) -> None:
        assert _serve(knowledge) == 0  # shows the notice
        assert _serve(knowledge) == 0  # does not
        first, second = created
        assert first.keys() == second.keys()
        for key in ("caller_audience", "screening", "search_backend", "transport", "remote_policy"):
            assert first[key] == second[key]
        assert first["caller_audience"] is None  # the owner, who reads everything

    def test_the_owner_still_reads_every_class(self) -> None:
        assert class_read_authorized(CONTACT_DETAILS_CLASS, None, None) is True

    def test_contact_details_stay_where_they_are(self, tmp_path: Path) -> None:
        # No choice and routing off: the text is not touched, exactly as before.
        assert (
            _route_values(
                raw_ref="raw/note.md",
                text=CONTACT_TEXT,
                frontmatter=None,
                config=None,
                knowledge_root=tmp_path,
            )
            == CONTACT_TEXT
        )

    def test_no_notice_when_the_operator_defines_the_class(self, tmp_path: Path) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "pii": {"recognizers": ["email"], "read_policy": {"access": "personal"}}
                }
            }
        }
        assert access.contact_policy_notice(config, cache_dir=tmp_path) is None

    def test_no_notice_once_a_choice_is_made(self, tmp_path: Path) -> None:
        config = {"access": {"version": 2, "contact_details": "readable"}}
        assert access.contact_policy_notice(config, cache_dir=tmp_path) is None


# ---------------------------------------------------------------------------
# status shows the choice
# ---------------------------------------------------------------------------


class TestStatusShowsTheChoice:
    @pytest.mark.parametrize(
        ("yaml_text", "line"),
        [
            ("", "not chosen"),
            ("access:\n  version: 2\n  contact_details: readable\n", "readable (left in place)"),
            (
                "access:\n  version: 2\n  contact_details: {protect: excluded}\n",
                "protect (routed to location 'excluded')",
            ),
            ("access:\n  contact_details: maybe\n", "invalid: "),
        ],
    )
    def test_status_line(self, knowledge: Path, yaml_text: str, line: str) -> None:
        _write(knowledge, yaml_text)
        info = status(_ks(knowledge))
        assert info["contact_details"].startswith(line)
        assert f"Contact details:      {line}" in format_status(info)
