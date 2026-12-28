# SPDX-License-Identifier: Apache-2.0
"""The access package's closed vocabularies (athenaeum#3284)."""

from __future__ import annotations

import ast
import enum
import subprocess
import sys
from pathlib import Path

import pytest

from athenaeum import access
from athenaeum.access import vocab
from athenaeum.access.vocab import (
    AsserterKind,
    Authorship,
    Channel,
    IdentityProof,
    PrincipalKind,
    Reason,
    Right,
)

EXPECTED: dict[type[enum.Enum], set[str]] = {
    Right: {
        "read",
        "propose",
        "write",
        "compile",
        "approve",
        "manage-policy",
        "manage-identities",
        "erase",
        "break-glass",
    },
    IdentityProof: {
        "none",
        "declared",
        "local-account",
        "holder-attested",
        "token-verified",
        "key-signed",
    },
    Authorship: {"unknown", "declared", "local-account", "key-signed", "confirmed", "witnessed"},
    PrincipalKind: {"person", "agent", "service", "librarian", "detector", "anonymous"},
    AsserterKind: {"self", "agent-inference", "third-party", "unknown"},
    Channel: {"cli", "stdio", "http", "hand-edit", "scheduled", "file-drop", "arrival"},
    Reason: {
        "granted",
        "granted-break-glass",
        "no-grant",
        "unknown-principal",
        "principal-inactive",
        "host-not-allowed",
        "client-type",
        "identity-too-weak",
        "act-channel",
        "agent-exceeds-person",
        "delegation-ceiling",
        "directory-unavailable",
        "policy-invalid",
        "no-policy",
        "audit-unwritable",
        "unknown-resource",
    },
}

ENUMS = list(EXPECTED)


@pytest.mark.parametrize("cls", ENUMS, ids=lambda c: c.__name__)
def test_members_match_the_specified_lists(cls: type[enum.Enum]) -> None:
    assert {m.value for m in cls} == EXPECTED[cls]


def test_every_vocabulary_is_exported() -> None:
    assert set(vocab.__all__) == {c.__name__ for c in ENUMS}


@pytest.mark.parametrize("cls", ENUMS, ids=lambda c: c.__name__)
def test_parsing_a_known_value_returns_the_member(cls: type[enum.Enum]) -> None:
    for value in EXPECTED[cls]:
        member = cls(value)
        assert member.value == value
        assert str(member) == value


@pytest.mark.parametrize("cls", ENUMS, ids=lambda c: c.__name__)
@pytest.mark.parametrize("bad", ["bogus", "READ", "", "manage_policy", " read"])
def test_parsing_an_unknown_value_raises_value_error(cls: type[enum.Enum], bad: str) -> None:
    with pytest.raises(ValueError):
        cls(bad)


@pytest.mark.parametrize("cls", ENUMS, ids=lambda c: c.__name__)
def test_each_vocabulary_has_an_integer_version_that_is_not_a_member(cls: type[enum.Enum]) -> None:
    version = cls.__dict__["VERSION"]
    assert type(version) is int and version >= 1
    assert "VERSION" not in cls.__members__
    assert getattr(cls, "VERSION") == version


@pytest.mark.parametrize("cls", ENUMS, ids=lambda c: c.__name__)
def test_members_are_strings(cls: type[enum.Enum]) -> None:
    for member in cls:
        assert isinstance(member, str)
        assert member == member.value


def test_acts_are_the_last_five_rights() -> None:
    assert Right.ACTS == frozenset(
        {
            Right.APPROVE,
            Right.MANAGE_POLICY,
            Right.MANAGE_IDENTITIES,
            Right.ERASE,
            Right.BREAK_GLASS,
        }
    )
    assert list(Right)[-5:] == sorted(Right.ACTS, key=list(Right).index)
    assert "ACTS" not in Right.__members__


def test_identity_proof_rank_orders_as_specified() -> None:
    order = [
        IdentityProof.NONE,
        IdentityProof.DECLARED,
        IdentityProof.LOCAL_ACCOUNT,
        IdentityProof.HOLDER_ATTESTED,
        IdentityProof.TOKEN_VERIFIED,
    ]
    ranks = [p.rank() for p in order]
    assert ranks == sorted(ranks) and len(set(ranks)) == len(ranks)
    assert IdentityProof.TOKEN_VERIFIED.rank() == IdentityProof.KEY_SIGNED.rank()
    assert all(isinstance(p.rank(), int) for p in IdentityProof)


def test_authorship_has_no_ordering_method() -> None:
    assert not hasattr(Authorship, "rank")
    assert not hasattr(Authorship.DECLARED, "rank")
    for op in ("__lt__", "__le__", "__gt__", "__ge__"):
        with pytest.raises(TypeError):
            getattr(Authorship.DECLARED, op)(Authorship.UNKNOWN)
    with pytest.raises(TypeError):
        _ = Authorship.DECLARED < Authorship.UNKNOWN  # type: ignore[operator]
    with pytest.raises(TypeError):
        _ = sorted(Authorship)  # type: ignore[type-var]


def test_authorship_reserved_values() -> None:
    assert Authorship.RESERVED == frozenset(
        {Authorship.KEY_SIGNED, Authorship.CONFIRMED, Authorship.WITNESSED}
    )
    assert "RESERVED" not in Authorship.__members__


def test_identity_proof_does_not_fall_back_to_string_order() -> None:
    with pytest.raises(TypeError):
        _ = IdentityProof.NONE < IdentityProof.DECLARED  # type: ignore[operator]


def _imported_top_level_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative import in access.vocab"
            assert node.module is not None
            found.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "attr", None) or getattr(func, "id", None)
            assert name not in {"import_module", "__import__"}, "dynamic import in access.vocab"
    return found


def test_vocab_imports_only_the_standard_library() -> None:
    assert vocab.__file__ is not None
    modules = _imported_top_level_modules(Path(vocab.__file__))
    assert modules, "expected at least one import"
    assert modules <= set(sys.stdlib_module_names) | {"__future__"}, modules


def test_facade_exports_the_vocabularies() -> None:
    for cls in ENUMS:
        assert getattr(access, cls.__name__) is cls
    assert {c.__name__ for c in ENUMS} <= set(access.__all__)
    assert set(access.__all__) <= set(dir(access))
    with pytest.raises(AttributeError):
        _ = access.NoSuchName  # type: ignore[attr-defined]


def test_facade_still_serves_can() -> None:
    from athenaeum.access.predicate import can as predicate_can

    assert access.can is predicate_can


def test_importing_vocab_loads_nothing_else_from_athenaeum() -> None:
    code = (
        "import sys\n"
        "import athenaeum.access.vocab\n"
        "loaded = sorted(m for m in sys.modules if m.startswith('athenaeum.'))\n"
        "print(','.join(loaded))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert set(out.split(",")) == {
        "athenaeum._rights_port",  # the package root loads this one leaf (athenaeum#3352)
        "athenaeum.access",
        "athenaeum.access.vocab",
    }
