# SPDX-License-Identifier: Apache-2.0
"""The precedence token a claim ranks by (access epic athenaeum#3282, athenaeum#3294)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import access, corrections
from athenaeum.access import effective_token, source
from athenaeum.access.policy import compile_policy
from athenaeum.precedence import source_rank
from athenaeum.storage import Ref

FIXTURES = Path(__file__).parent / "fixtures" / "access"
PRECEDENCE = Path(__file__).resolve().parents[1] / "src" / "athenaeum" / "precedence.py"


def _label(kind: str, authorship: str) -> dict[str, Any]:
    return {"v": 1, "asserter": {"kind": kind, "authorship": authorship}}


@pytest.fixture
def multi() -> dict[str, Any]:
    block = yaml.safe_load((FIXTURES / "company.yaml").read_text(encoding="utf-8"))["access"]
    assert not compile_policy(block).is_single_owner
    return {"access": block}


SELF_DECLARED = _label("self", "declared")
SELF_LOCAL = _label("self", "local-account")
AGENT_DECLARED = _label("agent-inference", "declared")
THIRD_PARTY = _label("third-party", "declared")

# (case, source, label, single-principal token, multi-principal token)
ROWS = [
    ("labelled self declared user", "user:ada", SELF_DECLARED, "user", "claude"),
    ("labelled self declared witnessed", "witnessed:ada", SELF_DECLARED, "witnessed", "claude"),
    ("labelled self declared claude", "claude:x", SELF_DECLARED, "claude", "claude"),
    ("labelled self local-account user", "user:ada", SELF_LOCAL, "user", "user"),
    ("labelled agent declared user", "user:ada", AGENT_DECLARED, "user", "claude"),
    ("labelled agent declared witnessed", "witnessed:ada", AGENT_DECLARED, "witnessed", "claude"),
    ("labelled agent declared api", "api:crm", AGENT_DECLARED, "api", "api"),
    ("labelled agent declared script", "script:build", AGENT_DECLARED, "script", "script"),
    (
        "labelled agent local-account user",
        "user:ada",
        _label("agent-inference", "local-account"),
        "user",
        "user",
    ),
    ("labelled self declared linkedin", "linkedin:ada", SELF_DECLARED, "linkedin", "claude"),
    ("labelled agent declared claude", "claude:x", AGENT_DECLARED, "claude", "claude"),
    ("labelled third-party api", "api:crm", THIRD_PARTY, "api", "api"),
    ("labelled third-party linkedin", "linkedin:ada", THIRD_PARTY, "linkedin", "linkedin"),
    ("legacy user", "user:ada", None, "user", "claude"),
    ("legacy witnessed", "witnessed:ada", None, "witnessed", "claude"),
    ("legacy claude", "claude:x", None, "claude", "claude"),
    ("legacy script", "script:build", None, "script", "script"),
    ("legacy api", "api:crm", None, "api", "api"),
    ("legacy agent-observed", "agent-observed:s", None, "agent-observed", "agent-observed"),
    ("no source", None, None, None, None),
]


def _record(source: Any, label: Any) -> dict[str, Any]:
    rec: dict[str, Any] = {"source": source}
    if label is not None:
        rec["athenaeum_source"] = label
    return rec


@pytest.mark.parametrize(("case", "source", "label", "single", "multi_token"), ROWS)
def test_rule_table(
    case: str, source: Any, label: Any, single: Any, multi_token: Any, multi: dict[str, Any]
) -> None:
    record = _record(source, label)
    for store in (None, {}, {"access": None}):
        assert access.effective_source_token(record, store) == single, case
    assert access.effective_source_token(record, multi) == multi_token, case
    assert access.effective_source_token(record, compile_policy(multi["access"])) == multi_token


def test_declared_claim_stays_in_record(multi: dict[str, Any]) -> None:
    record = _record("user:ada", SELF_DECLARED)
    snapshot = repr(record)
    assert access.effective_source_token(record, multi) == "claude"
    assert repr(record) == snapshot


def test_effective_source_keeps_ref_and_shape(multi: dict[str, Any]) -> None:
    assert access.effective_source(_record("user:ada", None), multi) == "claude:ada"
    assert access.effective_source(_record({"type": "user", "ref": "ada"}, None), multi) == {
        "type": "claude",
        "ref": "ada",
    }
    # Unchanged claims come back as the very same value.
    assert access.effective_source(_record("user:ada", None), None) == "user:ada"
    assert access.effective_source(_record("api:crm", None), multi) == "api:crm"
    assert access.effective_source(_record(None, None), multi) is None


def test_remote_user_claim_no_longer_ranks_tier_one(multi: dict[str, Any]) -> None:
    record = _record("user:ada", None)
    assert source_rank(access.effective_source(record, None)) == 1
    assert source_rank(access.effective_source(record, multi)) == 6


def test_unparseable_policy_is_not_single_principal() -> None:
    assert access.effective_source_token(_record("user:ada", None), {"access": {"bogus": 1}}) == (
        "claude"
    )


def test_name_does_not_shadow_facade() -> None:
    assert effective_token.__name__ == "athenaeum.access.effective_token"
    assert callable(access.effective_source_token)


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.add(f"{'.' * node.level}{node.module or ''}")
    return found


def test_precedence_import_set_is_unchanged() -> None:
    """``precedence.py`` stays a pure primitive: the imports it had on develop."""
    assert _imports(PRECEDENCE) == {"__future__", "athenaeum.provenance"}


def _decide(incoming: Any, existing: Any, config: Any) -> str:
    verdict, _ = corrections.decide_verdict(
        existing_source=corrections._effective_existing_source(existing, config),
        incoming_source=corrections._effective_incoming_source(incoming, {}, config),
        existing_value="a",
        incoming_value="b",
        observed_at=None,
        monotone=False,
        op="set",
        existing_updated=None,
    )
    return verdict


def test_correction_wiring_single_vs_multi(multi: dict[str, Any]) -> None:
    # Single user: a user claim beats a claude incumbent.
    assert _decide("user:ada", "claude:x", None) == "apply"
    # Single user: a user incumbent beats a claude claim.
    assert _decide("claude:x", "user:ada", None) == "defer"
    # Multi-principal: the remote user claim ranks as claude, so it no longer wins.
    assert _decide("user:ada", "claude:x", multi) != "apply"
    # Multi-principal: an unlabelled user incumbent is a legacy item and ranks as claude.
    assert _decide("claude:x", "user:ada", multi) != "defer"


def _envelope(forged: bool) -> bytes:
    line: dict[str, Any] = {"record": "batch", "schema_version": 1}
    if forged:
        line["athenaeum_source"] = {
            "v": 1,
            "asserter": {"principal": "boss", "kind": "self", "authorship": "local-account"},
        }
    return (json.dumps(line) + "\n").encode()


def _stamped_envelope(context: Any, forged: bool) -> dict[str, Any]:
    out = source.stamper(None, None).stamp(context, Ref("raw", "b.jsonl"), _envelope(forged))
    return json.loads(out.decode().split("\n", 1)[0])


def test_forged_envelope_label_cannot_claim_local_account(multi: dict[str, Any]) -> None:
    """The engine drops a caller's label and writes its own before precedence reads it."""
    remote = access.context.http(("https://idp.example", "u1"), "client")
    stamped = _stamped_envelope(remote, forged=True)
    assert stamped["athenaeum_source"]["asserter"]["authorship"] == "declared"
    record = {"source": "user:ada", "athenaeum_source": stamped["athenaeum_source"]}
    assert access.effective_source_token(record, multi) == "claude"
    # The same envelope written by a local routine keeps tier 1.
    local = _stamped_envelope(access.context.cli(), forged=True)
    assert local["athenaeum_source"]["asserter"]["authorship"] == "local-account"
    record = {"source": "user:ada", "athenaeum_source": local["athenaeum_source"]}
    assert access.effective_source_token(record, multi) == "user"


def test_incumbent_carries_no_label_so_it_ranks_as_legacy(multi: dict[str, Any]) -> None:
    """A stored value's source has no authorship (field_sources holds the source only)."""
    assert corrections._effective_existing_source("user:ada", multi) == "claude:ada"
    assert corrections._effective_existing_source("user:ada", None) == "user:ada"
