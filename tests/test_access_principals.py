# SPDX-License-Identifier: Apache-2.0
"""Tests for the principals registry (athenaeum#3286). Labels and links, never a grant."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from athenaeum.access import principals as P
from athenaeum.config import resolve_principals_path

_OPENER = None


@pytest.fixture(autouse=True)
def _real_store_opener(open_test_store):
    """Expose the ``open_test_store`` opener to the module-level helper below."""
    global _OPENER
    _OPENER = open_test_store
    yield
    _OPENER = None


def _real_store(root):
    """A real store over *root* (athenaeum#4121); closed at teardown by the opener."""
    return _OPENER(root)

FP = "SHA256:Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA"

V2 = f"""\
version: 2
people:
  - id: ada
    label: Ada Example
    identities:
      - {{iss: https://idp.example.org, sub: u-1}}
      - ldap: {{base: "dc=example,dc=org", uid: ada}}
        valid_from: 2026-03-01
  - id: bo
    identities:
      - {{iss: https://idp.example.org, provider_ids: {{entra_tid: t1, entra_oid: o1}}}}
services:
  - id: release-bot
    label: Release bot
    owner: ada
    identities:
      - {{iss: https://idp.example.org, sub: svc-release}}
installations:
  - fingerprint: "{FP}"
    label: Ada laptop
    person: ada
    accepted_by: bo
    valid_from: 2026-04-01T09:00:00Z
    revoked_at: 2026-06-01T00:00:00Z
"""

V1 = """\
version: 1
writers:
  - label: release-bot
    type: software_agent
    iss: https://idp.example.org
    sub: svc-release-bot
  - label: Org Example
    type: organization
    iss: https://idp.example.org
    sub: org-1
"""


def t(y: int, m: int, d: int) -> datetime:
    return datetime(y, m, d, tzinfo=UTC)


def test_v1_file_loads_and_resolves(tmp_path: Path) -> None:
    path = tmp_path / "writer-registry.yaml"
    path.write_text(V1, encoding="utf-8")
    reg = P.load_principals(path)
    assert reg.version == 2
    bot = reg.resolve(("https://idp.example.org", "svc-release-bot"))
    assert bot is not None and bot.id == "release-bot" and bot.kind == "agent"
    org = reg.resolve_asserter({"iss": "https://idp.example.org", "sub": "org-1"}, at=t(2020, 1, 1))
    assert org is not None and org.asserter_type == "organization"
    assert reg.resolve(("https://idp.example.org", "nobody")) is None


def test_v1_defects_still_raise_legacy_error() -> None:
    with pytest.raises(P.WriterRegistryError, match="duplicate writer label"):
        dup = "  - label: release-bot\n    type: person\n    iss: i\n    sub: s\n"
        P.parse_principals(V1 + dup)
    assert issubclass(P.WriterRegistryError, P.PrincipalsError)


def test_v2_resolves_every_key_shape() -> None:
    reg = P.parse_principals(V2)
    at = t(2026, 5, 1)
    assert reg.resolve(("https://idp.example.org", "u-1"), at).id == "ada"  # type: ignore[union-attr]
    assert reg.resolve(("ldap", "dc=example,dc=org", "ada"), at).id == "ada"  # type: ignore[union-attr]
    assert reg.resolve(("https://idp.example.org", "entra", "t1", "o1"), at).id == "bo"  # type: ignore[union-attr]
    svc = reg.resolve(("https://idp.example.org", "svc-release"), at)
    assert svc is not None and svc.kind == "service" and svc.owner == "ada"
    assert reg.resolve(("install", FP), at).id == "ada"  # type: ignore[union-attr]
    assert reg.resolve((), at) is None


def test_service_without_owner_raises() -> None:
    text = "version: 2\nservices:\n  - id: s\n    identities: [{iss: i, sub: s}]\n"
    with pytest.raises(P.PrincipalsError, match="owner"):
        P.parse_principals(text)
    blank = "version: 2\nservices:\n  - id: s\n    owner: ' '\n"
    with pytest.raises(P.PrincipalsError, match="owner"):
        P.parse_principals(blank)
    unknown = "version: 2\nservices:\n  - id: s\n    owner: ghost\n"
    with pytest.raises(P.PrincipalsError, match="not a listed person"):
        P.parse_principals(unknown)


def test_later_link_does_not_change_earlier_resolution() -> None:
    reg = P.parse_principals(V2)
    key = ("https://idp.example.org", "u-1")
    before = reg.resolve(key, t(2026, 2, 1))
    moved = reg.with_link("bo", key, t(2026, 9, 1), now=t(2026, 8, 1))
    assert moved.resolve(key, t(2026, 2, 1)) == before
    assert moved.resolve(key, t(2026, 8, 31)).id == "ada"  # type: ignore[union-attr]
    assert moved.resolve(key, t(2026, 9, 1)).id == "bo"  # type: ignore[union-attr]
    assert reg.resolve(key, t(2026, 10, 1)).id == "ada"  # type: ignore[union-attr]


def test_link_before_valid_from_is_unresolved() -> None:
    reg = P.parse_principals(V2)
    key = ("ldap", "dc=example,dc=org", "ada")
    assert reg.resolve(key, t(2026, 2, 28)) is None
    assert reg.resolve(key, t(2026, 3, 1)).id == "ada"  # type: ignore[union-attr]
    # naive datetimes read as UTC
    assert reg.resolve(key, datetime(2026, 3, 2)).id == "ada"  # type: ignore[union-attr]


def test_with_link_is_append_only() -> None:
    reg = P.parse_principals(V2)
    key = ("ldap", "dc=example,dc=org", "ada")
    with pytest.raises(P.PrincipalsError, match="append-only"):
        reg.with_link("bo", key, t(2026, 1, 1), now=t(2025, 12, 1))
    with pytest.raises(P.PrincipalsError, match="unknown principal"):
        reg.with_link("ghost", key, t(2027, 1, 1), now=t(2026, 8, 1))


def test_with_link_refuses_a_backdated_link() -> None:
    """An undated (v2, no valid_from) key cannot be re-pointed at the past."""
    reg = P.parse_principals(V2)
    key = ("https://idp.example.org", "u-1")
    now = t(2026, 12, 10)
    last_month = t(2026, 11, 10)
    before = {at: reg.resolve(key, at) for at in (t(2026, 1, 1), t(2026, 11, 20))}
    with pytest.raises(P.PrincipalsError, match="past"):
        reg.with_link("bo", key, last_month, now=now)
    # the refused call changed nothing, and a link starting now is accepted
    assert {at: reg.resolve(key, at) for at in before} == before
    moved = reg.with_link("bo", key, now, now=now)
    assert moved.resolve(key, t(2026, 11, 20)).id == "ada"  # type: ignore[union-attr]
    assert moved.resolve(key, now).id == "bo"  # type: ignore[union-attr]


@pytest.mark.parametrize("iss", ["install", "ldap"])
def test_reserved_iss_refused_in_registry_file(iss: str) -> None:
    """A people identity cannot claim an ``install``/``ldap`` namespace key."""
    bad = V2.replace(
        "- {iss: https://idp.example.org, sub: u-1}",
        f'- {{iss: {iss}, sub: "{FP}", valid_from: 2027-01-01}}',
    )
    with pytest.raises(P.PrincipalsError, match="reserved"):
        P.parse_principals(bad)


@pytest.mark.parametrize("iss", ["install", "ldap"])
def test_reserved_iss_refused_in_a_version_1_registry(iss: str, tmp_path: Path) -> None:
    """A legacy writer entry cannot claim an ``install``/``ldap`` key either."""
    bad = V1.replace(
        "iss: https://idp.example.org\n    sub: svc-release-bot", f'iss: {iss}\n    sub: "{FP}"'
    )
    assert bad != V1
    with pytest.raises(P.WriterRegistryError, match="reserved"):
        P.parse_principals(bad)
    path = tmp_path / "writer-registry.yaml"
    path.write_text(bad, encoding="utf-8")
    with pytest.raises(P.PrincipalsError, match="reserved"):
        P.load_principals(path)


@pytest.mark.parametrize("iss", ["install", "ldap"])
def test_self_declared_asserter_cannot_borrow_reserved_namespace(iss: str) -> None:
    """A frontmatter asserter ``{iss: install, sub: <fingerprint>}`` does not resolve."""
    reg = P.parse_principals(V2)
    at = t(2026, 5, 1)
    assert reg.resolve(("install", FP), at).id == "ada"  # type: ignore[union-attr]
    assert reg.resolve_asserter({"iss": iss, "sub": FP}, at) is None
    # an ordinary OIDC asserter still resolves
    ok = reg.resolve_asserter({"iss": "https://idp.example.org", "sub": "u-1"}, at)
    assert ok is not None and ok.id == "ada"


def test_installation_window_and_revocation() -> None:
    reg = P.parse_principals(V2)
    key = ("install", FP)
    assert reg.resolve(key, t(2026, 3, 31)) is None
    assert reg.resolve(key, t(2026, 4, 2)).id == "ada"  # type: ignore[union-attr]
    assert reg.resolve(key, t(2026, 6, 1)) is None
    assert reg.resolve(key, t(2026, 7, 1)) is None


def test_default_time_is_now() -> None:
    reg = P.parse_principals(V2)
    assert reg.resolve(("https://idp.example.org", "u-1")).id == "ada"  # type: ignore[union-attr]
    assert reg.resolve(("install", FP)) is None  # revoked in the past


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ("version: 3\n", "unsupported version"),
        ("", "empty document"),
        ("- a\n", "mapping"),
        ("version: 2\npeople: nope\n", "must be a list"),
        ("version: 2\npeople:\n  - label: x\n", "'id'"),
        ("version: 2\npeople:\n  - id: a\n  - id: a\n", "duplicate id"),
        ("version: 2\npeople:\n  - id: a\n    identities: [{iss: i}]\n", "no derivable"),
        ("version: 2\npeople:\n  - id: a\n    identities: [{ldap: {base: b}}]\n", "ldap"),
        (
            "version: 2\npeople:\n  - id: a\n    identities:\n"
            "      - {iss: i, sub: s}\n      - {iss: i, sub: s}\n",
            "same time",
        ),
        (
            "version: 2\npeople:\n  - id: a\n    identities: [{iss: i, sub: s, valid_from: x}]\n",
            "valid_from",
        ),
    ],
)
def test_malformed_v2_raises(body: str, match: str) -> None:
    with pytest.raises(P.PrincipalsError, match=match):
        P.parse_principals(body)


@pytest.mark.parametrize(
    ("old", "new", "match"),
    [
        (f'"{FP}"', '"MD5:aa"', "fingerprint"),
        ("person: ada", "person: ghost", "person"),
        ("accepted_by: bo", "accepted_by: ghost", "accepted_by"),
        ("revoked_at: 2026-06-01T00:00:00Z", "revoked_at: 2026-01-01", "after valid_from"),
        ("valid_from: 2026-04-01T09:00:00Z", "valid_from: null", "valid_from"),
    ],
)
def test_malformed_installation_raises(old: str, new: str, match: str) -> None:
    assert old in V2
    with pytest.raises(P.PrincipalsError, match=match):
        P.parse_principals(V2.replace(old, new))


def test_duplicate_installation_fingerprint_raises() -> None:
    extra = (
        f'  - fingerprint: "{FP}"\n    label: dup\n    person: ada\n'
        "    accepted_by: ada\n    valid_from: 2026-01-01\n"
    )
    with pytest.raises(P.PrincipalsError, match="duplicate installation"):
        P.parse_principals(V2 + extra)


def test_missing_file_is_empty_and_bad_file_raises(tmp_path: Path) -> None:
    assert P.load_principals(tmp_path / "absent.yaml").principals == ()
    bad = tmp_path / "p.yaml"
    bad.write_text("version: 2\nservices: [{id: s}]\n", encoding="utf-8")
    with pytest.raises(P.PrincipalsError):
        P.load_principals(bad)


def test_principals_confer_no_rights() -> None:
    fields = set(P.Principal.__dataclass_fields__)
    assert not {"rights", "grants", "role", "roles", "permissions"} & fields


def test_facade_exports_principals() -> None:
    import athenaeum.access as access

    assert access.PrincipalRegistry is P.PrincipalRegistry
    assert access.load_principals is P.load_principals


class TestResolver:
    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_PRINCIPALS", raising=False)
        monkeypatch.delenv("ATHENAEUM_WRITER_REGISTRY", raising=False)

    def test_default_and_yaml(self, tmp_path: Path) -> None:
        assert resolve_principals_path(tmp_path) == tmp_path / "principals.yaml"
        cfg = {"access": {"principals": "sub/p.yaml"}}
        assert resolve_principals_path(tmp_path, cfg) == tmp_path / "sub" / "p.yaml"

    def test_env_wins(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_PRINCIPALS", str(tmp_path / "e.yaml"))
        cfg = {"access": {"principals": "p.yaml"}}
        assert resolve_principals_path(tmp_path, cfg) == tmp_path / "e.yaml"

    def test_legacy_key_is_fallback(self, tmp_path: Path) -> None:
        legacy = {"librarian": {"writer_registry_path": "w.yaml"}}
        assert resolve_principals_path(tmp_path, legacy) == tmp_path / "w.yaml"
        both = {**legacy, "access": {"principals": "p.yaml"}}
        assert resolve_principals_path(tmp_path, both) == tmp_path / "p.yaml"

    def test_legacy_env_is_fallback(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_WRITER_REGISTRY", str(tmp_path / "w.yaml"))
        assert resolve_principals_path(tmp_path) == tmp_path / "w.yaml"

    def test_legacy_default_file_used_only_when_alone(self, tmp_path: Path) -> None:
        (tmp_path / "writer-registry.yaml").write_text(V1, encoding="utf-8")
        assert resolve_principals_path(tmp_path) == tmp_path / "writer-registry.yaml"
        (tmp_path / "principals.yaml").write_text(V2, encoding="utf-8")
        assert resolve_principals_path(tmp_path) == tmp_path / "principals.yaml"

    def test_configured_loader_reads_legacy_file(self, tmp_path: Path) -> None:
        (tmp_path / "writer-registry.yaml").write_text(V1, encoding="utf-8")
        reg = P.load_configured_principals(_real_store(tmp_path))
        assert reg.resolve(("https://idp.example.org", "svc-release-bot")) is not None
