# SPDX-License-Identifier: Apache-2.0
"""Parse and validate the ``access:`` block (athenaeum#3285)."""

from __future__ import annotations

import copy
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest
import yaml

from athenaeum.access.policy import Policy, PolicyError, compile_policy, load_policy
from athenaeum.access.vocab import Right
from athenaeum.config_core import parse_config

FIXTURES = Path(__file__).parent / "fixtures" / "access"


def _block(name: str) -> dict[str, Any]:
    loaded = yaml.safe_load((FIXTURES / name).read_text(encoding="utf-8"))
    block: dict[str, Any] = loaded["access"]
    return block


@pytest.fixture
def company() -> dict[str, Any]:
    return _block("company.yaml")


@pytest.mark.parametrize("name", ["company.yaml", "consultants.yaml"])
def test_fixtures_compile(name: str) -> None:
    policy = compile_policy(_block(name))
    assert not policy.is_single_owner
    assert policy.version == 2
    assert policy.grants
    assert len(policy.version_hash) == 64


def test_fixture_contents_compile_into_typed_fields(company: dict[str, Any]) -> None:
    policy = compile_policy(company)
    assert policy.operator == "person:ada"
    assert policy.approval_mode == "local-channels"
    assert set(policy.stores) == {"company", "people"}
    assert policy.hosts["desk"]["type"] == "confidential"
    assert policy.roles["reader"] == frozenset({Right.READ})
    contributor = policy.grants[1]
    assert contributor.rights == frozenset({Right.READ, Right.PROPOSE})
    assert contributor.on == ("company", "people")
    assert contributor.role == "contributor"


def test_policy_is_immutable(company: dict[str, Any]) -> None:
    policy = compile_policy(company)
    with pytest.raises(AttributeError):
        policy.operator = "person:eve"  # type: ignore[misc]
    assert isinstance(policy.stores, MappingProxyType)
    with pytest.raises(TypeError):
        policy.stores["x"] = {}  # type: ignore[index]
    with pytest.raises(TypeError):
        policy.stores["company"]["scope"] = "x"  # type: ignore[index]
    company["stores"]["company"]["scope"] = "mutated"
    assert policy.stores["company"]["scope"] == "shared"


def _set_on(grant: dict[Any, Any], value: Any) -> None:
    grant.pop(True, None)
    grant["on"] = value


def _mutate(block: dict[str, Any], fn: Any) -> dict[str, Any]:
    out = copy.deepcopy(block)
    fn(out)
    return out


@pytest.mark.parametrize(
    ("mutation", "path", "fragment"),
    [
        (
            lambda b: b["roles"].update(reader=["read", "teleport"]),
            "access.roles.reader[1]",
            "unknown right",
        ),
        (
            lambda b: (
                b["grants"][0].update(rights=["fly"], role=None) or b["grants"][0].pop("role")
            ),
            "access.grants[0].rights[0]",
            "unknown right",
        ),
        (lambda b: _set_on(b["grants"][0], "nowhere"), "access.grants[0].on", "unknown store"),
        (
            lambda b: _set_on(b["grants"][1], ["company", "nowhere"]),
            "access.grants[1].on[1]",
            "unknown store",
        ),
        (
            lambda b: b["approval"].update(mode="witnessed"),
            "access.approval.mode",
            "not available in this version",
        ),
        (lambda b: b["hosts"]["desk"].pop("type"), "access.hosts.desk.type", "required"),
        (
            lambda b: b.update(principals={"ada": {}}),
            "access.principals",
            "expected a non-empty string",
        ),
        (
            lambda b: b["hosts"]["desk"].update(type="secret"),
            "access.hosts.desk.type",
            "not one of",
        ),
        (lambda b: b.update(surprise=1), "access.surprise", "unknown key"),
        (
            lambda b: b["stores"]["company"].update(bogus=1),
            "access.stores.company.bogus",
            "unknown key",
        ),
        (lambda b: b.update(version=1), "access.version", "not supported"),
        (lambda b: b.pop("version"), "access.version", "required"),
        (lambda b: b.update(version=2.0), "access.version", "not supported"),
        (lambda b: b.update(version=True), "access.version", "not supported"),
        (lambda b: b.update(break_glass=None), "access.break_glass", "expected a mapping"),
        (lambda b: b.update(arrival=None), "access.arrival", "expected a mapping"),
        (lambda b: b.update(authority=None), "access.authority", "expected a mapping"),
        (lambda b: b["grants"][0].update(to="nobody"), "access.grants[0].to", "not a grantee"),
        (lambda b: b["grants"][0].update(rights=["read"]), "access.grants[0]", "exactly one"),
        (lambda b: b["grants"][0].update(role="ghost"), "access.grants[0].role", "unknown role"),
        (
            lambda b: b["stores"]["company"].update(hosts=["ghost"]),
            "access.stores.company.hosts[0]",
            "unknown host",
        ),
        (
            lambda b: b["stores"]["company"]["identity"].update(min="trust-me"),
            "access.stores.company.identity.min",
            "unknown proof",
        ),
        (lambda b: b.update(contact_details="hidden"), "access.contact_details", "readable"),
        (
            lambda b: b["cross_queues"].update(report_unanswerable="no"),
            "access.cross_queues.report_unanswerable",
            "true or false",
        ),
    ],
)
def test_invalid_blocks_name_the_key_path(
    company: dict[str, Any], mutation: Any, path: str, fragment: str
) -> None:
    with pytest.raises(PolicyError) as excinfo:
        compile_policy(_mutate(company, mutation))
    assert excinfo.value.path == path
    assert str(excinfo.value).startswith(f"{path}: ")
    assert fragment in str(excinfo.value)
    assert isinstance(excinfo.value, ValueError)


def test_non_mapping_block_fails() -> None:
    with pytest.raises(PolicyError, match="access: expected a mapping"):
        compile_policy(["version", 2])  # type: ignore[arg-type]


def test_version_hash_is_stable_across_key_order(company: dict[str, Any]) -> None:
    def reverse(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: reverse(v) for k, v in reversed(list(value.items()))}
        if isinstance(value, list):
            return [reverse(v) for v in value]
        return value

    assert compile_policy(reverse(company)).version_hash == compile_policy(company).version_hash


def test_version_hash_changes_with_content(company: dict[str, Any]) -> None:
    other = _mutate(company, lambda b: b["stores"]["company"].update(scope="private"))
    assert compile_policy(other).version_hash != compile_policy(company).version_hash


def test_missing_block_is_single_owner() -> None:
    policy = compile_policy(None)
    assert policy.is_single_owner
    assert policy == Policy.single_owner()
    assert policy.grants == ()
    assert len(policy.version_hash) == 64
    assert load_policy(None) == policy
    assert load_policy({}) == policy
    assert load_policy({"access": None}) == policy


def test_single_owner_hash_differs_from_any_real_block(company: dict[str, Any]) -> None:
    assert Policy.single_owner().version_hash != compile_policy(company).version_hash


def test_load_policy_reads_through_the_config_loader(tmp_path: Path) -> None:
    text = (FIXTURES / "consultants.yaml").read_text(encoding="utf-8")
    config = parse_config(text, tmp_path)
    policy = load_policy(config)
    assert policy == compile_policy(_block("consultants.yaml"))


def test_load_policy_ignores_policy_files_inside_a_store(tmp_path: Path) -> None:
    store = tmp_path / "store" / "_store"
    store.mkdir(parents=True)
    (store / "access.yaml").write_text("access: {version: 2, operator: person:eve}\n")
    assert load_policy(parse_config(None, tmp_path)).is_single_owner


def test_facade_exports_policy_names() -> None:
    import athenaeum.access as facade

    assert facade.compile_policy is compile_policy
    assert facade.Policy is Policy
    assert facade.PolicyError is PolicyError
    assert facade.load_policy is load_policy


def test_unquoted_on_key_is_read_as_on() -> None:
    # YAML 1.1 parses an unquoted `on:` as the boolean True; the fixtures
    # deliberately leave it unquoted, as an operator's hand-written file would.
    assert "on: " in (FIXTURES / "company.yaml").read_text(encoding="utf-8")
    raw = yaml.safe_load((FIXTURES / "company.yaml").read_text(encoding="utf-8"))["access"]
    assert True in raw["grants"][0]
    assert compile_policy(raw).grants[0].on == ("company",)


@pytest.mark.parametrize("section", ["hosts", "stores", "roles", "grants"])
def test_an_empty_yaml_section_means_none_declared(section: str) -> None:
    raw = yaml.safe_load(f"version: 2\noperator: person:ada\n{section}:\n")
    assert raw[section] is None
    policy = compile_policy(raw)
    assert policy.hosts == {}
    assert policy.stores == {}
    assert policy.roles == {}
    assert policy.grants == ()
    absent = compile_policy({"version": 2, "operator": "person:ada"})
    assert policy.version_hash == absent.version_hash
    assert section not in policy.data
