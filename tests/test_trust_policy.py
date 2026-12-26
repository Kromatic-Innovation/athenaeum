# SPDX-License-Identifier: Apache-2.0
"""The trust-policy interface, its settings and its loader (athenaeum#4176)."""

from __future__ import annotations

import dataclasses
import importlib.metadata
from collections.abc import Callable
from typing import Any

import pytest

from athenaeum import trust_policy as tp
from athenaeum.trust_graph import COMPARISON_RELATIONS
from athenaeum.trust_policy_settings import (
    configured_trust_policy_mode,
    resolve_trust_policy_mode,
    resolve_trust_policy_options,
    resolve_trust_policy_provider,
)


class _Policy:
    interface_version = 1

    def compare(self, q: tp.SourceQuestion) -> None:
        return None


class _FakeEntryPoint:
    def __init__(self, name: str, target: Any, *, broken: Exception | None = None) -> None:
        self.name = name
        self.value = f"{name.replace('-', '_')}_pkg:factory"
        self.loads = 0
        self._target = target
        self._broken = broken

    def load(self) -> Any:
        self.loads += 1
        if self._broken is not None:
            raise self._broken
        return self._target


Install = Callable[..., list[str]]


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch) -> Install:
    """Replace the installed entry points; returns the groups looked up."""

    def _install(*entries: _FakeEntryPoint) -> list[str]:
        groups: list[str] = []

        def fake_entry_points(**kwargs: Any) -> list[_FakeEntryPoint]:
            groups.append(kwargs.get("group", ""))
            return list(entries)

        monkeypatch.setattr(importlib.metadata, "entry_points", fake_entry_points)
        return groups

    return _install


def _config(**section: Any) -> dict[str, Any]:
    return {"trust_policy": {"provider": "acme", **section}}


class TestInterface:
    @pytest.mark.parametrize(
        ("shape", "fields"),
        [
            (
                tp.SourceQuestion,
                "incoming existing entity_type field evidence_kind operation page_uid "
                "reference engine_outcome dry_run",
            ),
            (tp.SourceAnswer, "relation reason"),
            (tp.RecallHit, "page_uid entity_type source updated"),
            (tp.RecallQuestion, "hits deadline"),
            (tp.Note, "label value"),
            (tp.AnswererQuestion, "item_id item_type store_id page_uids candidates"),
        ],
    )
    def test_field_names_are_pinned_and_the_shape_is_frozen(self, shape: Any, fields: str) -> None:
        names = [f.name for f in dataclasses.fields(shape)]
        assert names == fields.split()
        built = shape(**dict.fromkeys(names, "x"))
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(built, names[0], "y")

    def test_version_and_relations(self) -> None:
        assert tp.INTERFACE_VERSION == 1
        assert tp.SUPPORTED_INTERFACE_VERSIONS == {1}
        assert tp.COMPARISON_RELATIONS is COMPARISON_RELATIONS
        assert all(hasattr(tp.TrustPolicy, name) for name in tp.POLICY_METHODS)

    def test_no_question_is_asked_yet(self) -> None:
        assert tp.ASKED_QUESTIONS == ()


class TestBuiltin:
    @pytest.mark.parametrize(
        "config",
        [
            None,
            {},
            {"trust_policy": None},
            {"trust_policy": {}},
            {"trust_policy": {"provider": "builtin"}},
            # With builtin, mode and options are not read.
            {"trust_policy": {"provider": "builtin", "mode": "active", "options": 3}},
        ],
    )
    def test_nothing_is_looked_up(self, config: Any, install: Install) -> None:
        groups = install(_FakeEntryPoint("builtin", _Policy))
        assert tp.load_trust_policy(config) is None
        assert groups == []
        assert resolve_trust_policy_mode(config) == "shadow"
        assert resolve_trust_policy_options(config) == {}

    def test_an_entry_point_named_builtin_is_never_loaded(self, install: Install) -> None:
        shadowing = _FakeEntryPoint("builtin", _Policy)
        install(shadowing, _FakeEntryPoint("acme", lambda options: _Policy()))
        assert tp.load_trust_policy({"trust_policy": {"provider": "builtin"}}) is None
        assert tp.load_trust_policy(_config()) is not None
        with pytest.raises(tp.TrustPolicyLoadError) as caught:
            tp.load_trust_policy(_config(provider="absent"))
        assert str(caught.value).endswith("Installed: acme")
        assert shadowing.loads == 0


class TestNamedPolicy:
    def test_the_factory_is_called_once_with_the_options(self, install: Install) -> None:
        calls: list[Any] = []

        class Full(_Policy):
            def suggest_answerers(self, q: Any) -> list[str]:
                return []

        policy = Full()

        def factory(options: Any) -> Any:
            calls.append(options)
            return policy

        entry = _FakeEntryPoint("acme", factory)
        groups = install(_FakeEntryPoint("other", None), entry)
        options = {"stewards": [{"field": "job_title", "source": "api:hr-system"}]}
        loaded = tp.load_trust_policy(_config(options=options))
        assert loaded is not None
        assert calls == [options]
        assert entry.loads == 1
        assert groups == ["athenaeum.trust_policies"]
        assert loaded.policy is policy
        assert (loaded.name, loaded.mode, loaded.interface_version) == ("acme", "shadow", 1)
        assert loaded.methods == {"compare", "suggest_answerers"}

    def test_a_factory_cannot_change_the_configuration(self, install: Install) -> None:
        def factory(options: Any) -> Any:
            options["stewards"].clear()
            return _Policy()

        install(_FakeEntryPoint("acme", factory))
        config = _config(options={"stewards": ["row"]})
        assert tp.load_trust_policy(config) is not None
        assert config == _config(options={"stewards": ["row"]})

    @pytest.mark.parametrize("section", [{}, {"options": None}, {"options": {}}])
    def test_no_options_is_an_empty_mapping(self, section: Any) -> None:
        assert resolve_trust_policy_options(_config(**section)) == {}

    def test_the_name_is_stripped(self) -> None:
        assert resolve_trust_policy_provider(_config(provider=" acme ")) == "acme"


class _NoVersion:
    def compare(self, q: Any) -> None: ...


class _VersionTwo(_NoVersion):
    interface_version = 2


class _TextVersion(_NoVersion):
    interface_version = "1"


class _BoolVersion(_NoVersion):
    interface_version = True


class _Misspelt:
    interface_version = 1

    def compair(self, q: Any) -> None: ...


class _MisspeltSubclass(tp.TrustPolicy):
    interface_version = 1

    def compair(self, q: Any) -> None: ...


class _RaisingProperty:
    @property
    def interface_version(self) -> int:
        raise RuntimeError("no")


def _raising_factory(options: Any) -> Any:
    raise KeyError("secret option text")


class TestLoadRefusals:
    @pytest.mark.parametrize(
        ("config", "needle", "mode"),
        [
            ({"trust_policy": ["acme"]}, "trust_policy must be a mapping", None),
            ({"trust_policy": "acme"}, "trust_policy must be a mapping", None),
            (_config(provider=None), "trust_policy.provider", "shadow"),
            (_config(provider="  "), "trust_policy.provider", "shadow"),
            (_config(provider=7, mode="active"), "trust_policy.provider", "active"),
            (_config(mode="loud"), "trust_policy.mode must be", "loud"),
            (_config(mode=None), "trust_policy.mode must be", None),
            (_config(mode=True), "trust_policy.mode must be", None),
            (_config(options=["x"]), "trust_policy.options", "shadow"),
            (_config(mode="active"), "trust_policy.mode 'active'", "active"),
        ],
    )
    def test_configuration_at_fault(
        self, config: Any, needle: str, mode: str | None, install: Install
    ) -> None:
        entry = _FakeEntryPoint("acme", lambda options: _Policy())
        install(entry)
        with pytest.raises(tp.TrustPolicyLoadError) as caught:
            tp.load_trust_policy(config)
        assert needle in str(caught.value)
        assert caught.value.mode == mode == configured_trust_policy_mode(config)
        assert "trust_policy" in caught.value.fix
        assert entry.loads == 0

    def test_unknown_name_lists_what_is_installed(self, install: Install) -> None:
        install(_FakeEntryPoint("zeta", None), _FakeEntryPoint("beta", None))
        with pytest.raises(tp.TrustPolicyLoadError, match="names 'acme'.*Installed: beta, zeta$"):
            tp.load_trust_policy(_config())
        install()
        with pytest.raises(tp.TrustPolicyLoadError, match="Installed: none$"):
            tp.load_trust_policy(_config())

    @pytest.mark.parametrize(
        ("entry", "needle"),
        [
            (_FakeEntryPoint("acme", None, broken=ModuleNotFoundError("x")), "ModuleNotFoundError"),
            (_FakeEntryPoint("acme", _raising_factory), "KeyError"),
            (_FakeEntryPoint("acme", "not callable"), "TypeError"),
            (_FakeEntryPoint("acme", lambda o: _NoVersion()), "no integer interface_version"),
            (_FakeEntryPoint("acme", lambda o: _TextVersion()), "no integer interface_version"),
            (_FakeEntryPoint("acme", lambda o: _BoolVersion()), "no integer interface_version"),
            (_FakeEntryPoint("acme", lambda o: None), "no integer interface_version"),
            (_FakeEntryPoint("acme", lambda o: _VersionTwo()), "interface_version 2"),
            (_FakeEntryPoint("acme", lambda o: _RaisingProperty()), "RuntimeError"),
            (_FakeEntryPoint("acme", lambda o: _Misspelt()), "misspelt method name"),
            (_FakeEntryPoint("acme", lambda o: _MisspeltSubclass()), "misspelt method name"),
        ],
    )
    def test_package_at_fault(self, entry: _FakeEntryPoint, needle: str, install: Install) -> None:
        install(entry)
        with pytest.raises(tp.TrustPolicyLoadError) as caught:
            tp.load_trust_policy(_config())
        message = str(caught.value)
        assert needle in message
        assert "'acme' (acme_pkg:factory)" in message
        assert "secret option text" not in message
        assert caught.value.mode == "shadow"
        assert "'acme'" in caught.value.fix


class TestMode:
    def test_active_is_refused_wherever_it_is_read(self) -> None:
        with pytest.raises(ValueError, match="does not ask a trust policy yet") as caught:
            resolve_trust_policy_mode(_config(mode="active"))
        assert "'mode: shadow' is accepted" in str(caught.value)

    def test_an_unknown_value_is_refused(self) -> None:
        with pytest.raises(ValueError, match="'shadow' or 'active', not 'loud'"):
            resolve_trust_policy_mode(_config(mode="loud"))

    @pytest.mark.parametrize("section", [{}, {"mode": "shadow"}])
    def test_shadow_is_the_default(self, section: Any) -> None:
        assert resolve_trust_policy_mode(_config(**section)) == "shadow"
