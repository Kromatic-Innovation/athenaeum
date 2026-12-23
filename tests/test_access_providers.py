# SPDX-License-Identifier: Apache-2.0
"""Identity providers as plug-ins (athenaeum#3287)."""

from __future__ import annotations

from typing import Any

import pytest

from athenaeum.access import providers as reg
from athenaeum.access.conformance import ProviderConformanceTests
from athenaeum.access.providers import Authenticated, Evidence
from athenaeum.access.providers import request as shim
from athenaeum.access.providers.local import LocalProvider, default_installation_lookup
from athenaeum.access.providers.oidc import OidcProvider
from athenaeum.access.vocab import IdentityProof
from athenaeum.storage.facade import facade_for
from tests.test_mcp_oauth_resource_server import (
    _no_ambient_serve_auth_env as _env_fixture,
)
from tests.test_mcp_oauth_resource_server import (
    corpus as _corpus_fixture,
)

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

_no_ambient_serve_auth_env = _env_fixture
corpus = _corpus_fixture

OWNER = {"iss": "https://idp.example.org", "sub": "owner-1"}
INSTALL = ("install", "SHA256:AbCdEf")


@pytest.fixture(autouse=True)
def _clean_registry():
    before = dict(reg._REGISTERED)
    yield
    reg._REGISTERED.clear()
    reg._REGISTERED.update(before)


class TestLocalConformance(ProviderConformanceTests):
    expected_proof = IdentityProof.LOCAL_ACCOUNT

    def make_provider(self):
        return LocalProvider(installation_lookup=lambda: None)

    def good_evidence(self):
        return Evidence(config={"owner": {"asserter": OWNER}})

    def bad_evidence(self):
        return [Evidence(), Evidence(config={}), Evidence(config={"owner": {"asserter": {}}})]


class TestLocalInstallationConformance(TestLocalConformance):
    def make_provider(self):
        return LocalProvider(installation_lookup=lambda: INSTALL)

    def bad_evidence(self):
        return ["raw"]


class TestOidcConformance(ProviderConformanceTests):
    expected_proof = IdentityProof.TOKEN_VERIFIED

    def make_provider(self):
        return OidcProvider()

    def good_evidence(self):
        return Evidence(claims=OWNER)

    def bad_evidence(self):
        return [Evidence(), Evidence(claims={}), Evidence(claims={"sub": 5, "iss": None})]


class TestLocal:
    def test_installation_identity_wins_over_owner(self) -> None:
        provider = LocalProvider(installation_lookup=lambda: INSTALL)
        got = provider.authenticate(Evidence(config={"owner": {"asserter": OWNER}}))
        assert got == Authenticated(INSTALL, IdentityProof.LOCAL_ACCOUNT)

    def test_owner_key_when_no_installation_identity(self) -> None:
        provider = LocalProvider(installation_lookup=lambda: None)
        got = provider.authenticate(Evidence(config={"owner": {"asserter": OWNER}}))
        assert got is not None
        assert got.identity_key == (OWNER["iss"], OWNER["sub"])
        assert got.identity_proof is IdentityProof.LOCAL_ACCOUNT

    def test_default_lookup_tolerates_missing_module(self, monkeypatch) -> None:
        import importlib

        def missing(name: str):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)

        monkeypatch.setattr(importlib, "import_module", missing)
        assert default_installation_lookup() is None

    def test_default_lookup_surfaces_a_dependency_missing_inside_the_module(
        self, monkeypatch
    ) -> None:
        import importlib

        def broken(name: str):
            raise ModuleNotFoundError("No module named 'cryptography'", name="cryptography")

        monkeypatch.setattr(importlib, "import_module", broken)
        with pytest.raises(ModuleNotFoundError):
            default_installation_lookup()

    def test_default_lookup_uses_installation_module(self, monkeypatch) -> None:
        import importlib
        import types

        fake = types.SimpleNamespace(installation_id_if_present=lambda cache_dir=None: INSTALL)
        monkeypatch.setattr(importlib, "import_module", lambda name: fake)
        assert default_installation_lookup() == INSTALL

    def test_default_lookup_tolerates_module_without_function(self, monkeypatch) -> None:
        import importlib
        import types

        monkeypatch.setattr(importlib, "import_module", lambda name: types.SimpleNamespace())
        assert default_installation_lookup() is None


class TestOidc:
    def test_records_client_id_and_expiry_and_ignores_roles(self) -> None:
        claims = {**OWNER, "azp": "client-9", "exp": 1900000000, "roles": ["admin"], "scp": "x"}
        got = OidcProvider().authenticate(Evidence(claims=claims))
        assert got is not None
        assert got.client_id == "client-9"
        assert got.expires_at == 1900000000.0
        assert got.scopes == ()
        assert got.identity_key == (OWNER["iss"], OWNER["sub"])

    def test_client_id_claim_fallback(self) -> None:
        got = OidcProvider().authenticate(Evidence(claims={**OWNER, "client_id": "c2"}))
        assert got is not None and got.client_id == "c2"


class _Fake:
    def authenticate(self, evidence: Evidence) -> Authenticated | None:
        return Authenticated(("fake", "who"), IdentityProof.HOLDER_ATTESTED)


class _FakeEntryPoint:
    def __init__(self, name: str, target: Any) -> None:
        self.name = name
        self._target = target

    def load(self) -> Any:
        return self._target


class TestRegistry:
    def test_entry_point_provider_is_selected_by_config(self, monkeypatch) -> None:
        import importlib.metadata

        seen: list[str] = []

        def fake_entry_points(**kwargs: Any):
            seen.append(kwargs.get("group", ""))
            return [_FakeEntryPoint("acme-sso", _Fake)]

        monkeypatch.setattr(importlib.metadata, "entry_points", fake_entry_points)
        config = {"access": {"identity": {"provider": "acme-sso"}}}
        name = reg.select_provider_name(config, resource_server=True)
        assert name == "acme-sso"
        got = reg.get_provider(name).authenticate(Evidence())
        assert got == Authenticated(("fake", "who"), IdentityProof.HOLDER_ATTESTED)
        assert seen and set(seen) == {"athenaeum.identity_providers"}
        # The same through the compatibility shim the server uses.
        assert shim.startup_provider_name(resource_server=False, config=config) == "acme-sso"
        assert shim.get_identity_provider("acme-sso").principal(Evidence()) == ("fake", "who")

    def test_entry_point_object_with_authenticate_is_used_as_is(self, monkeypatch) -> None:
        import importlib.metadata

        monkeypatch.setattr(
            importlib.metadata, "entry_points", lambda **kw: [_FakeEntryPoint("inst", _Fake())]
        )
        assert reg.get_provider("inst").authenticate(Evidence()) is not None

    def test_entry_point_without_authenticate_is_refused(self, monkeypatch) -> None:
        import importlib.metadata

        monkeypatch.setattr(
            importlib.metadata, "entry_points", lambda **kw: [_FakeEntryPoint("bad", object)]
        )
        with pytest.raises(ValueError, match="authenticate"):
            reg.get_provider("bad")

    def test_entry_point_cannot_shadow_a_builtin(self, monkeypatch) -> None:
        import importlib.metadata

        monkeypatch.setattr(
            importlib.metadata, "entry_points", lambda **kw: [_FakeEntryPoint("local", _Fake)]
        )
        assert isinstance(reg.get_provider("local"), LocalProvider)

    def test_programmatic_register_and_unknown_name(self) -> None:
        reg.register_provider("prog", _Fake())
        assert reg.get_provider("prog").authenticate(Evidence()) is not None
        with pytest.raises(ValueError, match="unknown identity provider"):
            reg.get_provider("nope-not-registered")

    def test_builtin_names_refuse_replacement(self) -> None:
        for name in ("local", "oidc"):
            with pytest.raises(ValueError, match="built in"):
                reg.register_provider(name, _Fake())
            with pytest.raises(ValueError, match="built in"):
                shim.register_identity_provider(name, OidcProvider())
        assert isinstance(reg.get_provider("oidc"), OidcProvider)

    def test_bad_registrations(self) -> None:
        with pytest.raises(ValueError):
            reg.register_provider("", _Fake())
        with pytest.raises(ValueError, match="authenticate"):
            reg.register_provider("x", object())  # type: ignore[arg-type]

    def test_registered_package_declares_the_group(self) -> None:
        import tomllib
        from pathlib import Path

        data = tomllib.loads(
            (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8")
        )
        group = data["project"]["entry-points"]["athenaeum.identity_providers"]
        assert set(group) >= {"local", "oidc"}


class TestSelection:
    @pytest.mark.parametrize(
        "config",
        [
            None,
            {},
            {"access": {}},
            {"access": {"identity": {}}},
            {"access": {"identity": {"provider": "  "}}},
            {"access": "x"},
        ],
    )
    def test_no_config_equals_todays_rule(self, config) -> None:
        assert reg.select_provider_name(config, resource_server=True) == "oidc"
        assert reg.select_provider_name(config, resource_server=False) == "local"
        assert shim.startup_provider_name(resource_server=True) == "oidc"
        assert shim.startup_provider_name(resource_server=False) == "local"

    def test_config_key_wins(self) -> None:
        config = {"access": {"identity": {"provider": "acme-sso"}}}
        assert reg.select_provider_name(config, resource_server=True) == "acme-sso"
        assert reg.select_provider_name(config, resource_server=False) == "acme-sso"

    def test_local_refused_on_resource_server(self) -> None:
        config = {"access": {"identity": {"provider": "local"}}}
        for select in (
            lambda: reg.select_provider_name(config, resource_server=True),
            lambda: shim.startup_provider_name(resource_server=True, config=config),
        ):
            with pytest.raises(ValueError, match="ignores token claims") as err:
                select()
            assert "athenaeum#3289" in str(err.value)
            assert "owner/installation identity" in str(err.value)

    def test_local_allowed_on_stdio(self) -> None:
        config = {"access": {"identity": {"provider": "local"}}}
        assert reg.select_provider_name(config, resource_server=False) == "local"
        assert shim.startup_provider_name(resource_server=False, config=config) == "local"

    def test_oidc_still_selectable_on_resource_server(self) -> None:
        config = {"access": {"identity": {"provider": "oidc"}}}
        assert reg.select_provider_name(config, resource_server=True) == "oidc"


class TestShimParity:
    def test_shim_builtins_match_new_providers(self) -> None:
        assert shim.LocalIdentityProvider is LocalProvider
        assert shim.OidcIdentityProvider is OidcProvider
        assert shim.get_identity_provider("oidc").principal(Evidence(claims=OWNER)) == (
            OWNER["iss"],
            OWNER["sub"],
        )


class TestLocalInstallIdentityOnStdio:
    """A local install WITH an installation key keeps owner treatment on stdio.

    The identity is now ``("install", <fingerprint>)`` instead of the
    ``owner.asserter`` key. A stdio/CLI process builds no vault gate
    (``enforce=False``), so no owner comparison sees the new shape; the one
    comparison that does (``access.can``) is only reached on a resource server,
    where ``local`` is refused.
    """

    def test_default_lookup_resolves_the_real_installation_key(self, tmp_path, monkeypatch) -> None:
        from athenaeum.access import install_key

        expected = install_key.installation_id(tmp_path)
        real = install_key.installation_id_if_present
        monkeypatch.setattr(
            install_key, "installation_id_if_present", lambda cache_dir=None: real(tmp_path)
        )
        found = LocalProvider().authenticate(Evidence(claims=None, config=None))
        assert found is not None
        assert found.identity_key == expected
        assert found.identity_key[0] == "install"

    def test_install_principal_is_not_gated_on_stdio(self, tmp_path) -> None:
        from athenaeum.access import install_key
        from athenaeum.request_context import RequestContext
        from athenaeum.vault_grant import caller_vault_read_check

        principal = install_key.installation_id(tmp_path)
        found = LocalProvider(
            installation_lookup=lambda: install_key.installation_id_if_present(tmp_path)
        ).authenticate(Evidence(claims=None, config=None))
        assert found is not None and found.identity_key == principal
        check = caller_vault_read_check(enforce=False, config=None, store=_real_store(tmp_path))
        assert check(RequestContext(principal=principal, transport="mcp"), "any-vault") is True


class TestCreateServerUsesLoadedConfig:
    """``create_server`` selects the provider from, and hands it, the config it loads."""

    def test_loaded_config_selects_provider_and_reaches_it(
        self, corpus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.mcp_server import create_server

        (corpus / "athenaeum.yaml").write_text(
            "search_backend: keyword\naccess:\n  identity:\n    provider: acme-config\n",
            encoding="utf-8",
        )
        seen: list[Any] = []

        class _Spy:
            def authenticate(self, evidence: Evidence) -> Authenticated | None:
                seen.append(evidence.config)
                return Authenticated(("spy", "x"), IdentityProof.DECLARED)

        monkeypatch.setitem(reg._REGISTERED, "acme-config", _Spy())
        server = create_server(facade_for(corpus, {"storage": {"history": "none"}}))
        assert server.identity_provider_name == "acme-config"  # type: ignore[attr-defined]
        assert server.current_principal() == ("spy", "x")  # type: ignore[attr-defined]
        assert seen and seen[0]["access"]["identity"]["provider"] == "acme-config"

    def test_no_config_selects_local_and_falls_back_to_loaded_owner(
        self, corpus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No config key: ``local``, as before; with no installation key, the owner key."""
        from athenaeum.access import install_key
        from athenaeum.mcp_server import create_server
        from athenaeum.models import asserter_identity_key

        asserter = {"iss": "https://idp.example.org", "sub": "owner-1"}
        (corpus / "athenaeum.yaml").write_text(
            "search_backend: keyword\nowner:\n  asserter:\n"
            "    iss: https://idp.example.org\n    sub: owner-1\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(install_key, "installation_id_if_present", lambda cache_dir=None: None)
        server = create_server(facade_for(corpus, {"storage": {"history": "none"}}))
        assert server.identity_provider_name == "local"  # type: ignore[attr-defined]
        assert server.current_principal() == tuple(  # type: ignore[attr-defined]
            asserter_identity_key(asserter)
        )
