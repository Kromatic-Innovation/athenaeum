# SPDX-License-Identifier: Apache-2.0
"""Group directories (athenaeum#3288)."""

from __future__ import annotations

from typing import Any

import pytest

from athenaeum.access import directories as reg
from athenaeum.access.conformance import DirectoryConformanceTests
from athenaeum.access.directories import (
    BUILTIN_DIRECTORY_NAMES,
    CachingDirectory,
    DirectoryNotFound,
    DirectoryUnavailable,
    build_directory,
    denial_for,
    get_directory,
    register_directory,
    select_directory_name,
)
from athenaeum.access.directories.base import parse_duration
from athenaeum.access.directories.entra_graph import EntraGraphDirectory
from athenaeum.access.directories.ldap import LdapDirectory, check_ldap_url, ldap3_search
from athenaeum.access.directories.oidc_claims import (
    OidcClaimsDirectory,
    TokenLifetimeError,
    check_token_lifetime,
)
from athenaeum.access.directories.scim import ScimDirectory
from athenaeum.access.directories.static import StaticDirectory
from athenaeum.access.vocab import Reason

ISS = "https://id.example.test"
ADA = (ISS, "ada")
BOB = (ISS, "bob")
NOBODY = (ISS, "nobody")
ENTRA_ADA = (ISS, "entra", "tenant-1", "oid-ada")
ENTRA_NOBODY = (ISS, "entra", "tenant-1", "oid-none")
BASE = "dc=example,dc=test"
LDAP_ADA = ("ldap", BASE, "ada")
LDAP_NOBODY = ("ldap", "dc=example,dc=test", "nobody")


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _clean_registry():
    before = dict(reg._REGISTERED)
    yield
    reg._REGISTERED.clear()
    reg._REGISTERED.update(before)


# --- fakes -----------------------------------------------------------------


def entra(transport, **kw):
    return EntraGraphDirectory(transport, tenant_id="tenant-1", issuer=ISS, **kw)


def graph_transport(users: dict[str, dict[str, Any]], online: list[bool] | None = None):
    def transport(path: str):
        if online is not None and not online[0]:
            raise ConnectionError("down")
        oid = path.split("/")[2].split("?")[0]
        user = users.get(oid)
        if user is None:
            raise DirectoryNotFound(oid)
        if path.endswith("$select=id,accountEnabled"):
            return {"id": oid, "accountEnabled": user["enabled"]}
        return {"value": [{"id": g, "displayName": "x"} for g in user["groups"]]}

    return transport


def scim_transport(users: dict[str, dict[str, Any]]):
    def transport(path: str, params):
        assert path == "/Users"
        uid = params["filter"].split('"')[1]
        return {"Resources": [users[uid]] if uid in users else []}

    return transport


def ldap_search(entries: dict[str, dict[str, list[str]]]):
    def search(base: str, flt: str, attrs):
        assert base == "dc=example,dc=test"
        uid = flt.removeprefix("(uid=").removesuffix(")")
        return [entries[uid]] if uid in entries else []

    return search


GROUPS = frozenset({"staff", "eng"})


# --- AC1: every directory passes the conformance kit -----------------------


class TestStaticConformance(DirectoryConformanceTests):
    expected_groups = GROUPS

    def make_directory(self):
        return StaticDirectory({"staff": [ADA, BOB], "eng": [ADA]})

    def known_key(self):
        return ADA

    def unknown_key(self):
        return NOBODY


class TestOidcClaimsConformance(DirectoryConformanceTests):
    expected_groups = GROUPS

    def make_directory(self):
        clock = Clock(100.0)
        directory = OidcClaimsDirectory(900, clock=clock)
        directory.observe(
            {"iss": ISS, "sub": "ada", "iat": 100, "exp": 400, "groups": ["staff", "eng"]}
        )
        return directory

    def known_key(self):
        return ADA

    def unknown_key(self):
        return NOBODY


class TestEntraConformance(DirectoryConformanceTests):
    expected_groups = GROUPS

    def make_directory(self):
        return entra(graph_transport({"oid-ada": {"enabled": True, "groups": ["staff", "eng"]}}))

    def known_key(self):
        return ENTRA_ADA

    def unknown_key(self):
        return ENTRA_NOBODY


class TestLdapConformance(DirectoryConformanceTests):
    expected_groups = frozenset(
        {"cn=staff,ou=groups,dc=example,dc=test", "CN=eng,ou=groups,dc=example,dc=test"}
    )

    def make_directory(self):
        return LdapDirectory(
            ldap_search(
                {
                    "ada": {
                        "memberOf": [
                            "cn=staff,ou=groups,dc=example,dc=test",
                            "CN=eng,ou=groups,dc=example,dc=test",
                        ]
                    }
                }
            ),
            base_dn=BASE,
        )

    def known_key(self):
        return LDAP_ADA

    def unknown_key(self):
        return LDAP_NOBODY


class TestScimConformance(DirectoryConformanceTests):
    expected_groups = GROUPS

    def make_directory(self):
        return ScimDirectory(
            scim_transport(
                {
                    "ada": {
                        "id": "ada",
                        "active": True,
                        "groups": [
                            {"value": "staff", "display": "S"},
                            {"value": "eng", "display": "E"},
                        ],
                    }
                }
            ),
            issuer=ISS,
        )

    def known_key(self):
        return (ISS, "ada")

    def unknown_key(self):
        return NOBODY


class TestCachedConformance(DirectoryConformanceTests):
    expected_groups = GROUPS

    def make_directory(self):
        return CachingDirectory(
            StaticDirectory({"staff": [ADA], "eng": [ADA]}),
            cache_ttl=60,
            max_offline=600,
            clock=Clock(),
        )

    def known_key(self):
        return ADA

    def unknown_key(self):
        return NOBODY


# --- AC2: the staleness bound refuses long-lived tokens --------------------


def _claims(lifetime: float, **extra: Any) -> dict[str, Any]:
    return {"iss": ISS, "sub": "ada", "iat": 1000, "exp": 1000 + lifetime, **extra}


def test_token_within_the_bound_is_accepted():
    assert check_token_lifetime(_claims(900), 900) == 900


def test_long_lived_token_is_refused_naming_both_numbers():
    with pytest.raises(TokenLifetimeError) as err:
        check_token_lifetime(_claims(3600), 900)
    assert "3600" in str(err.value) and "900" in str(err.value)


@pytest.mark.parametrize("claims", [{"iss": ISS, "sub": "a"}, {"iat": 1, "exp": "x"}, {"exp": 5}])
def test_token_without_a_readable_lifetime_is_refused(claims):
    with pytest.raises(TokenLifetimeError):
        check_token_lifetime(claims, 900)


def test_default_bound_is_fifteen_minutes():
    clock = Clock(1000.0)
    directory = OidcClaimsDirectory(clock=clock)
    assert directory.max_group_staleness == 900
    assert directory.observe(_claims(901, groups=["staff"])) is None
    assert directory.observe(_claims(900, groups=["staff"])) == ADA


def test_long_lived_token_yields_no_groups_and_drops_earlier_ones():
    clock = Clock(1000.0)
    directory = OidcClaimsDirectory(900, clock=clock)
    directory.observe(_claims(300, groups=["staff"]))
    assert directory.groups(ADA) == frozenset({"staff"})
    directory.observe(_claims(7200, groups=["admins"]))
    assert isinstance(directory.groups(ADA), DirectoryUnavailable)
    assert isinstance(directory.active(ADA), DirectoryUnavailable)


def test_token_groups_stop_at_expiry():
    clock = Clock(1000.0)
    directory = OidcClaimsDirectory(900, clock=clock)
    directory.observe(_claims(300, groups=["staff"]))
    clock.now = 1299
    assert directory.groups(ADA) == frozenset({"staff"})
    clock.now = 1300
    assert isinstance(directory.groups(ADA), DirectoryUnavailable)


def test_non_list_groups_claim_is_no_groups():
    directory = OidcClaimsDirectory(900, clock=Clock(1000.0))
    directory.observe(_claims(300, groups="staff"))
    assert directory.groups(ADA) == frozenset()


def test_oidc_claims_is_not_cached_by_build_directory():
    built = build_directory(
        {"access": {"directory": {"source": "oidc", "max_group_staleness": "10m"}}},
        clock=Clock(),
    )
    assert isinstance(built, OidcClaimsDirectory)
    assert built.max_group_staleness == 600


# --- AC3, AC4: max_offline fails closed; removal within cache_ttl ----------


class Flaky:
    """A backend whose answers a test sets, and which can go offline."""

    def __init__(self) -> None:
        self.online = True
        self.members: dict[tuple[str, ...], frozenset[str]] = {ADA: frozenset({"staff"})}
        self.calls = 0

    def groups(self, key):
        self.calls += 1
        if not self.online:
            return DirectoryUnavailable("down")
        return self.members.get(tuple(key), frozenset())

    def active(self, key):
        self.calls += 1
        if not self.online:
            return DirectoryUnavailable("down")
        return tuple(key) in self.members


def _cached(backend: Flaky, clock: Clock) -> CachingDirectory:
    return CachingDirectory(backend, cache_ttl=60, max_offline=600, clock=clock)


def test_answers_are_cached_for_cache_ttl():
    backend, clock = Flaky(), Clock()
    directory = _cached(backend, clock)
    assert directory.groups(ADA) == frozenset({"staff"})
    clock.now += 59
    directory.groups(ADA)
    assert backend.calls == 1
    clock.now += 1
    directory.groups(ADA)
    assert backend.calls == 2


def test_offline_serves_the_last_good_answer_until_max_offline_then_fails_closed():
    backend, clock = Flaky(), Clock()
    directory = _cached(backend, clock)
    assert directory.active(ADA) is True
    backend.online = False
    clock.now += 61
    assert directory.active(ADA) is True  # stale but inside max_offline
    clock.now += 539  # 600s since the last successful contact
    assert directory.active(ADA) is True
    clock.now += 1
    result = directory.active(ADA)
    assert isinstance(result, DirectoryUnavailable)
    assert denial_for(directory, ADA) is Reason.DIRECTORY_UNAVAILABLE
    assert isinstance(directory.groups(ADA), DirectoryUnavailable)


def test_never_seen_identity_offline_fails_closed_at_once():
    backend, clock = Flaky(), Clock()
    backend.online = False
    assert isinstance(_cached(backend, clock).active(ADA), DirectoryUnavailable)


def test_recovery_after_max_offline_serves_fresh_answers_again():
    backend, clock = Flaky(), Clock()
    directory = _cached(backend, clock)
    directory.active(ADA)
    backend.online = False
    clock.now += 700
    assert isinstance(directory.active(ADA), DirectoryUnavailable)
    backend.online = True
    assert directory.active(ADA) is True


def test_removal_makes_the_principal_inactive_within_cache_ttl():
    backend, clock = Flaky(), Clock()
    directory = _cached(backend, clock)
    assert denial_for(directory, ADA) is None
    del backend.members[ADA]
    clock.now += 60  # exactly cache_ttl later
    assert directory.active(ADA) is False
    assert denial_for(directory, ADA) is Reason.PRINCIPAL_INACTIVE
    assert directory.groups(ADA) == frozenset()


@pytest.mark.parametrize("kind", ["entra", "scim", "ldap", "static"])
def test_removal_in_each_backend_resolves_to_principal_inactive(kind):
    clock = Clock()
    if kind == "entra":
        users = {"oid-ada": {"enabled": True, "groups": ["staff"]}}
        inner, key = entra(graph_transport(users)), ENTRA_ADA
        remove = lambda: users.pop("oid-ada")  # noqa: E731
    elif kind == "scim":
        users = {"ada": {"id": "ada", "active": True, "groups": []}}
        inner, key = ScimDirectory(scim_transport(users), issuer=ISS), ADA
        remove = lambda: users["ada"].update(active=False)  # noqa: E731
    elif kind == "ldap":
        entries = {"ada": {"memberOf": ["cn=staff,dc=example,dc=test"]}}
        inner, key = LdapDirectory(ldap_search(entries), base_dn=BASE), LDAP_ADA
        remove = lambda: entries["ada"].update(nsAccountLock=["true"])  # noqa: E731
    else:
        holder = {"d": StaticDirectory({"staff": [ADA]})}

        class Swap:
            def groups(self, k):
                return holder["d"].groups(k)

            def active(self, k):
                return holder["d"].active(k)

        inner, key = Swap(), ADA
        remove = lambda: holder.update(d=StaticDirectory({"staff": [ADA]}, inactive=[ADA]))  # noqa: E731
    directory = CachingDirectory(inner, cache_ttl=60, max_offline=600, clock=clock)
    assert denial_for(directory, key) is None
    remove()
    clock.now += 60
    assert denial_for(directory, key) is Reason.PRINCIPAL_INACTIVE
    assert directory.groups(key) == frozenset()


def test_transport_failure_is_unavailable_not_empty():
    online = [False]
    users = {"oid-ada": {"enabled": True, "groups": ["staff"]}}
    directory = entra(graph_transport(users, online))
    assert isinstance(directory.groups(ENTRA_ADA), DirectoryUnavailable)
    assert isinstance(directory.active(ENTRA_ADA), DirectoryUnavailable)

    def boom(*_a):
        raise TimeoutError

    assert isinstance(ScimDirectory(boom, issuer=ISS).active(ADA), DirectoryUnavailable)
    assert isinstance(LdapDirectory(boom, base_dn=BASE).active(LDAP_ADA), DirectoryUnavailable)
    assert isinstance(ScimDirectory(lambda *_: {}, issuer=ISS).active(ADA), DirectoryUnavailable)


def test_ldap_filter_value_is_escaped():
    seen: list[str] = []

    def search(base, flt, attrs):
        seen.append(flt)
        return []

    LdapDirectory(search, base_dn=BASE).active(("ldap", "dc=example,dc=test", "a*)(uid=*"))
    assert seen == ["(uid=a\\2a\\29\\28uid=\\2a)"]


def test_ldap_ambiguous_match_is_not_active():
    two = [{"memberOf": []}, {"memberOf": []}]
    assert LdapDirectory(lambda *_: two, base_dn=BASE).active(LDAP_ADA) is False


def test_entra_disabled_account_has_no_groups():
    users = {"oid-ada": {"enabled": False, "groups": ["staff"]}}
    directory = entra(graph_transport(users))
    assert directory.active(ENTRA_ADA) is False
    assert directory.groups(ENTRA_ADA) == frozenset()


# --- entra: group ids, tenant scoping, pagination ---------------------------


class Counting:
    """Wrap a transport and count calls."""

    def __init__(self, inner):
        self.inner, self.calls = inner, 0

    def __call__(self, *args):
        self.calls += 1
        return self.inner(*args)


def test_entra_returns_group_ids_so_same_display_name_stays_distinct():
    def transport(path):
        if "transitiveMemberOf" in path:
            return {
                "value": [
                    {"id": "gid-real-admins", "displayName": "admins"},
                    {"id": "gid-fake-admins", "displayName": "admins"},
                ]
            }
        return {"id": "oid-ada", "accountEnabled": True}

    got = entra(transport).groups(ENTRA_ADA)
    assert got == frozenset({"gid-real-admins", "gid-fake-admins"})
    assert "admins" not in got


@pytest.mark.parametrize(
    "key",
    [
        (ISS, "entra", "other-tenant", "oid-ada"),
        ("https://evil.example.test", "entra", "tenant-1", "oid-ada"),
        (ISS, "oid-ada"),
        (ISS, "entra", "oid-ada"),
        (ISS, "other", "tenant-1", "oid-ada"),
        (ISS, "entra", "tenant-1", ""),
        (),
    ],
)
def test_entra_foreign_keys_are_unknown_with_no_transport_call(key):
    users = {"oid-ada": {"enabled": True, "groups": ["staff"]}}
    counted = Counting(graph_transport(users))
    directory = entra(counted)
    assert directory.groups(key) == frozenset()
    assert directory.active(key) is False
    assert counted.calls == 0


def test_entra_issuer_is_optional_but_tenant_is_required():
    users = {"oid-ada": {"enabled": True, "groups": ["staff"]}}
    no_issuer = EntraGraphDirectory(graph_transport(users), tenant_id="tenant-1")
    assert no_issuer.active(("https://any.example.test", "entra", "tenant-1", "oid-ada")) is True
    with pytest.raises(ValueError, match="tenant_id"):
        EntraGraphDirectory(graph_transport(users), tenant_id=" ")


def test_entra_follows_next_link_pagination():
    pages = {
        "first": {"value": [{"id": "g1"}], "@odata.nextLink": "https://graph.microsoft.com/p2"},
        "https://graph.microsoft.com/p2": {"value": [{"id": "g2"}]},
    }
    seen: list[str] = []

    def transport(path):
        seen.append(path)
        if "transitiveMemberOf" in path:
            return pages["first"]
        if path in pages:
            return pages[path]
        return {"id": "oid-ada", "accountEnabled": True}

    assert entra(transport).groups(ENTRA_ADA) == frozenset({"g1", "g2"})
    assert seen[-1] == "https://graph.microsoft.com/p2"


def test_entra_endless_pagination_fails_closed():
    def transport(path):
        if "transitiveMemberOf" in path or path.endswith("/loop"):
            return {"value": [], "@odata.nextLink": "https://graph.microsoft.com/loop"}
        return {"id": "oid-ada", "accountEnabled": True}

    assert isinstance(entra(transport).groups(ENTRA_ADA), DirectoryUnavailable)


# --- scim: issuer scoping and exact id match --------------------------------


def _scim(resources, calls=None):
    def transport(path, params):
        if calls is not None:
            calls.append(params)
        return {"Resources": resources}

    return ScimDirectory(transport, issuer=ISS)


def test_scim_server_ignoring_the_filter_cannot_return_another_user():
    other = {"id": "bob", "active": True, "groups": [{"value": "admins"}]}
    directory = _scim([other])
    assert directory.active(ADA) is False
    assert directory.groups(ADA) == frozenset()


def test_scim_duplicate_match_is_not_found():
    dup = {"id": "ada", "active": True, "groups": [{"value": "staff"}]}
    directory = _scim([dup, dict(dup)])
    assert directory.active(ADA) is False
    assert directory.groups(ADA) == frozenset()


def test_scim_picks_the_exact_match_among_extra_resources():
    ada = {"id": "ada", "active": True, "groups": [{"value": "staff"}]}
    directory = _scim([{"id": "bob", "active": True}, ada])
    assert directory.groups(ADA) == frozenset({"staff"})


@pytest.mark.parametrize(
    "key", [("https://other.example.test", "ada"), (ISS,), (ISS, "ada", "x"), (ISS, ""), ()]
)
def test_scim_foreign_issuer_or_shape_is_unknown_with_no_transport_call(key):
    calls: list[Any] = []
    directory = _scim([{"id": "ada", "active": True}], calls)
    assert directory.active(key) is False
    assert directory.groups(key) == frozenset()
    assert calls == []


def test_scim_requires_an_issuer():
    with pytest.raises(ValueError, match="issuer"):
        ScimDirectory(lambda *_: {}, issuer="")


# --- group identity, ldap base pin, nextLink origin, ldap TLS ---------------


def test_ldap_same_cn_in_different_ous_stays_distinct():
    entry = {
        "memberOf": [
            " cn=admins,ou=it,dc=example,dc=test ",
            "cn=admins,ou=guests,dc=example,dc=test",
        ]
    }
    got = LdapDirectory(lambda *_: [entry], base_dn=BASE).groups(LDAP_ADA)
    assert got == frozenset(
        {"cn=admins,ou=it,dc=example,dc=test", "cn=admins,ou=guests,dc=example,dc=test"}
    )
    assert "admins" not in got


def test_scim_same_display_name_stays_distinct():
    user = {
        "id": "ada",
        "active": True,
        "groups": [
            {"value": "gid-1", "display": "admins"},
            {"value": "gid-2", "display": "admins"},
        ],
    }
    assert _scim([user]).groups(ADA) == frozenset({"gid-1", "gid-2"})


@pytest.mark.parametrize(
    "key",
    [
        ("ldap", "dc=other,dc=test", "ada"),
        ("ldap", "DC=example,DC=test", "ada"),
        ("ldap", BASE),
        (ISS, BASE, "ada"),
        (),
    ],
)
def test_ldap_foreign_base_is_unknown_with_no_search_call(key):
    calls: list[Any] = []

    def search(*args):
        calls.append(args)
        return [{"memberOf": ["cn=g,dc=example,dc=test"]}]

    directory = LdapDirectory(search, base_dn=BASE)
    assert directory.active(key) is False
    assert directory.groups(key) == frozenset()
    assert calls == []


def test_ldap_requires_a_base_dn():
    with pytest.raises(ValueError, match="base_dn"):
        LdapDirectory(lambda *_: [], base_dn="")


@pytest.mark.parametrize(
    "link",
    [
        "https://evil.example.test/v1.0/next",
        "http://graph.microsoft.com/v1.0/next",
        "//graph.microsoft.com/v1.0/next",
        "/v1.0/next",
    ],
)
def test_entra_next_link_to_another_origin_is_never_followed(link):
    seen: list[str] = []

    def transport(path):
        seen.append(path)
        if "transitiveMemberOf" in path:
            return {"value": [{"id": "g1"}], "@odata.nextLink": link}
        return {"id": "oid-ada", "accountEnabled": True}

    assert isinstance(entra(transport).groups(ENTRA_ADA), DirectoryUnavailable)
    assert link not in seen


def test_entra_graph_base_must_be_https():
    with pytest.raises(ValueError, match="https"):
        EntraGraphDirectory(lambda p: {}, tenant_id="t", graph_base="http://graph.example.test")


@pytest.mark.parametrize(
    "url", ["ldap://ldap.example.test", "http://ldap.example.test", "ldap.example.test", ""]
)
def test_ldap3_search_refuses_cleartext_before_connecting(url, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_ldap3(name, *a, **k):
        assert name != "ldap3", "ldap3 must not be imported before the URL is refused"
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_ldap3)
    with pytest.raises(ValueError, match="refusing LDAP url"):
        ldap3_search(url, "cn=svc,dc=example,dc=test", "secret")


def test_ldap_url_check_accepts_encrypted_forms():
    assert check_ldap_url("ldaps://ldap.example.test") is True
    assert check_ldap_url("LDAPS://ldap.example.test") is True
    assert check_ldap_url("ldap://ldap.example.test", start_tls=True) is False
    with pytest.raises(ValueError):
        check_ldap_url("ldap://ldap.example.test", start_tls=False)


def test_cache_rejects_inverted_bounds():
    with pytest.raises(ValueError, match="max_offline"):
        CachingDirectory(Flaky(), cache_ttl=100, max_offline=10, clock=Clock())


# --- registry, selection, durations ----------------------------------------


def test_builtin_names_and_alias():
    assert set(BUILTIN_DIRECTORY_NAMES) == {"static", "oidc-claims", "entra-graph", "ldap", "scim"}
    assert select_directory_name({"access": {"directory": {"source": "oidc"}}}) == "oidc-claims"
    assert select_directory_name(None) == "static"
    assert isinstance(get_directory("oidc", clock=Clock()), OidcClaimsDirectory)
    assert isinstance(get_directory("static"), StaticDirectory)


def test_unknown_directory_is_refused():
    with pytest.raises(ValueError, match="unknown group directory"):
        get_directory("nope")


@pytest.mark.parametrize("name", [*BUILTIN_DIRECTORY_NAMES, "oidc"])
def test_builtin_cannot_be_replaced(name):
    with pytest.raises(ValueError, match="built in"):
        register_directory(name, StaticDirectory)


def test_registered_directory_is_built():
    register_directory("custom", lambda **kw: StaticDirectory({"g": [ADA]}))
    assert get_directory("custom").groups(ADA) == frozenset({"g"})


def test_entry_point_directory_cannot_shadow_a_builtin(monkeypatch):
    class Entry:
        name = "static"

        def load(self):
            raise AssertionError("must not load")

    monkeypatch.setattr(reg, "_entry_points", lambda: [Entry()])
    assert isinstance(get_directory("static"), StaticDirectory)


def test_entry_point_directory_is_loaded(monkeypatch):
    class Entry:
        name = "viaep"

        def load(self):
            return lambda **kw: StaticDirectory({"g": [ADA]})

    monkeypatch.setattr(reg, "_entry_points", lambda: [Entry()])
    assert get_directory("viaep").active(ADA) is True


def test_builtin_entry_points_are_declared():
    import importlib.metadata as md

    names = {e.name for e in md.entry_points(group=reg.ENTRY_POINT_GROUP)}
    assert set(BUILTIN_DIRECTORY_NAMES) <= names


def test_build_directory_applies_configured_durations():
    config = {
        "access": {"directory": {"source": "static", "cache_ttl": "1h", "max_offline": "72h"}}
    }
    built = build_directory(config, clock=Clock(), members={"staff": [ADA]})
    assert isinstance(built, CachingDirectory)
    assert (built._ttl, built._max_offline) == (3600, 72 * 3600)
    # a long cache_ttl alone does not trip the default max_offline
    longer = build_directory({"access": {"directory": {"cache_ttl": "6h"}}}, clock=Clock())
    assert isinstance(longer, CachingDirectory)


@pytest.mark.parametrize(
    ("value", "seconds"),
    [(0, 0), (90, 90), ("12h", 43200), ("15m", 900), ("2d", 172800), ("30", 30)],
)
def test_parse_duration(value, seconds):
    assert parse_duration(value) == seconds


@pytest.mark.parametrize("value", [-1, True, "", "soon", "1w", None, 1.5])
def test_parse_duration_rejects(value):
    with pytest.raises(ValueError):
        parse_duration(value)
