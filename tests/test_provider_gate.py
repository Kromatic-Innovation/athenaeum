# SPDX-License-Identifier: Apache-2.0
"""``store_allowed_providers``: which providers may be sent store content (athenaeum#4062)."""

from __future__ import annotations

from typing import Any

import pytest

from athenaeum import provider, provider_gate
from athenaeum.provider import VALID_PROVIDERS, build_llm_client
from athenaeum.provider_gate import store_allowed_providers
from athenaeum.storage import DEFAULT_ADAPTER_NAME


def _config(**stores: dict[str, Any]) -> dict[str, Any]:
    """Settings whose ``access:`` block holds *stores* and one grant on the first."""
    return {
        "access": {
            "version": 2,
            "operator": "person:ada",
            "stores": stores,
            "grants": [{"to": "owner", "rights": ["read"], "on": next(iter(stores))}],
        }
    }


def _main(**conditions: Any) -> dict[str, Any]:
    """A store at the default storage location."""
    return {"location": DEFAULT_ADAPTER_NAME, **conditions}


def test_the_module_offers_only_the_helper() -> None:
    assert provider_gate.__all__ == ["store_allowed_providers"]


# -- allowed --------------------------------------------------------------------------


def test_an_install_with_no_access_block_allows_every_provider() -> None:
    assert store_allowed_providers({}) == VALID_PROVIDERS


def test_a_store_with_no_llm_list_allows_every_provider() -> None:
    assert store_allowed_providers(_config(main=_main())) == VALID_PROVIDERS


def test_a_block_that_does_not_name_the_default_location_allows_every_provider() -> None:
    config = _config(other={"location": "elsewhere", "llm": ["claude-cli"]})
    assert store_allowed_providers(config) == VALID_PROVIDERS


def test_a_full_list_is_answered_in_the_provider_modules_order() -> None:
    config = _config(main=_main(llm=list(reversed(VALID_PROVIDERS))))
    assert store_allowed_providers(config) == VALID_PROVIDERS


# -- refused --------------------------------------------------------------------------


@pytest.mark.parametrize("only", VALID_PROVIDERS)
def test_a_provider_the_store_does_not_list_is_left_out(only: str) -> None:
    assert store_allowed_providers(_config(main=_main(llm=[only]))) == (only,)


def test_an_empty_list_allows_no_provider() -> None:
    assert store_allowed_providers(_config(main=_main(llm=[]))) == ()


def test_the_default_locations_store_answers_whatever_it_is_called() -> None:
    config = _config(
        main={"location": "elsewhere", "llm": ["api"]},
        renamed=_main(llm=["claude-cli"]),
    )
    assert store_allowed_providers(config) == ("claude-cli",)


def test_an_access_block_that_does_not_compile_allows_no_provider() -> None:
    config = _config(main=_main(llm=["api"]))
    config["access"]["version"] = "not-a-version"
    assert store_allowed_providers(config) == ()


# -- the answer, passed on as ``allowed_providers=`` ------------------------------------


@pytest.mark.parametrize(("llm", "built"), [(["api"], ["api"]), (["claude-cli"], []), ([], [])])
def test_a_client_is_built_only_for_a_provider_the_gate_allows(
    monkeypatch: pytest.MonkeyPatch, llm: list[str], built: list[str]
) -> None:
    calls: list[str] = []

    def construct(name: str, *args: Any, **kwargs: Any) -> object:
        calls.append(name)
        return object()

    monkeypatch.delenv("ATHENAEUM_LLM_PROVIDER", raising=False)
    monkeypatch.setattr(provider, "_construct_client", construct)
    # With no ``llm:`` settings the client asked for is the ``api`` one.
    client = build_llm_client(
        {},
        aspect="compile",
        api_key="sk-test",
        allowed_providers=store_allowed_providers(_config(main=_main(llm=llm))),
    )
    assert calls == built
    assert (client is not None) is bool(built)
