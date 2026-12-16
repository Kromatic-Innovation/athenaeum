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
from athenaeum.storage import Ref, facade_for

FIXTURES = Path(__file__).parent / "fixtures" / "access"
PRECEDENCE = Path(__file__).resolve().parents[1] / "src" / "athenaeum" / "precedence.py"


def _label(kind: str, authorship: str) -> dict[str, Any]:
    return {"v": 1, "asserter": {"kind": kind, "authorship": authorship}}


def _string_keys(node: Any) -> Any:
    """YAML 1.1 reads a bare ``on:`` key as ``True``; the storage facade fingerprints its
    config with ``sort_keys``, which cannot order a bool against a str."""
    if isinstance(node, dict):
        return {("on" if k is True else k): _string_keys(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_string_keys(v) for v in node]
    return node


@pytest.fixture
def multi() -> dict[str, Any]:
    block = _string_keys(
        yaml.safe_load((FIXTURES / "company.yaml").read_text(encoding="utf-8"))["access"]
    )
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


REMOTE_DECLARED = {
    "v": 1,
    "asserter": {"principal": "remote", "kind": "self", "authorship": "declared"},
}
LOCAL_ACCOUNT = {
    "v": 1,
    "asserter": {"principal": "boss", "kind": "self", "authorship": "local-account"},
}


def _run(
    tmp_path: Path,
    content_reader: Any,
    *,
    config: dict[str, Any] | None,
    stored_source: str,
    incoming_source: str,
    label: dict[str, Any] | None,
    op: str = "set",
    shape: str = "scalar",
) -> tuple[str, str]:
    """Drive one correction through the applier; return (disposition, page text)."""
    from athenaeum.storage import load_entity_index
    from tests.test_corrections import _envelope, _fields_config, _write_page

    wiki = tmp_path / "wiki"
    if shape == "scalar":
        page = _write_page(
            wiki,
            "p.md",
            {"uid": "person-a", "type": "person", "name": "A", "role": "old"},
        )
        page.write_text(
            page.read_text().replace(
                "role: old", f"role: old\nfield_sources:\n  role: {stored_source!r}"
            )
        )
        record = {"target": {"uid": "person-a"}, "op": "set", "field": "role", "value": "new"}
    else:
        page = _write_page(
            wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A", "backlinks": ["c-b"]}
        )
        page.write_text(
            page.read_text().replace(
                "backlinks:\n  - c-b",
                "backlinks:\n  - c-b\nfield_sources:\n  backlinks:\n"
                f"    - value: c-b\n      source: {stored_source}",
            )
        )
        record = {"target": {"uid": "person-a"}, "op": op, "field": "backlinks", "value": "c-b"}
    record.update({"record": "correction", "source": incoming_source})
    record["observed_at"] = "2099-01-01T00:00:00Z"
    fields = _fields_config(**{"role": {"shape": "scalar", "writers": ["w"]}})
    fields["librarian"]["corrections"]["fields"]["backlinks"] = {
        "shape": "list",
        "writers": ["w"],
    }
    cfg = {**(config or {}), **fields}
    envelope = _envelope(submitter="w")
    if label is not None:
        envelope["athenaeum_source"] = label
    index = load_entity_index(wiki, reader=content_reader)
    result = corrections.process_correction_record(
        record,
        envelope,
        index=index,
        store=facade_for(tmp_path, {"storage": {"history": "none"}}),
        registry_entities={},
        config=cfg,
    )
    return result.disposition, page.read_text()


def test_remote_user_claim_ranks_as_claude_end_to_end(tmp_path, content_reader, multi) -> None:
    """The breaking change: a remote ``user:`` claim no longer beats a tier-2 incumbent."""
    args = {"stored_source": "linkedin:x", "incoming_source": "user:ada"}
    disp, text = _run(tmp_path / "s", content_reader, config=None, label=None, **args)
    assert disp == "applied" and "role: new" in text  # single-principal: unchanged
    disp, text = _run(tmp_path / "m", content_reader, config=multi, label=REMOTE_DECLARED, **args)
    assert disp != "applied" and "role: old" in text
    # A local-account label keeps tier 1.
    disp, text = _run(tmp_path / "l", content_reader, config=multi, label=LOCAL_ACCOUNT, **args)
    assert disp == "applied" and "role: new" in text


@pytest.mark.parametrize(
    "incoming", ["claude:x", "api:crm", "script:job", "linkedin:x", "user:ada"]
)
def test_stored_operator_user_value_is_not_overwritten_by_remote(
    tmp_path, content_reader, multi, incoming
) -> None:
    """Option A: the incumbent keeps its own token, so no remote claim newly beats it."""
    disp, text = _run(
        tmp_path,
        content_reader,
        config=multi,
        label=REMOTE_DECLARED,
        stored_source="user:ada",
        incoming_source=incoming,
    )
    assert disp != "applied"
    assert "role: old" in text


@pytest.mark.parametrize("incoming", ["claude:x", "api:crm", "user:ada"])
def test_remote_remove_does_not_displace_stored_user_value(
    tmp_path, content_reader, multi, incoming
) -> None:
    disp, text = _run(
        tmp_path,
        content_reader,
        config=multi,
        label=REMOTE_DECLARED,
        stored_source="user:ada",
        incoming_source=incoming,
        op="remove",
        shape="list",
    )
    assert disp != "applied"
    assert "c-b" in text


def test_effective_source_is_applied_to_incoming_only() -> None:
    """The applier has no incumbent re-typing helper: a stored source is passed as is."""
    assert not hasattr(corrections, "_effective_existing_source")


@pytest.mark.parametrize("token", ["script", "model-prior", "unsourced"])
def test_self_declared_rule_only_demotes(token: str, multi: dict[str, Any]) -> None:
    """A token already ranked below ``claude`` keeps its rank rather than being raised."""
    record = _record(f"{token}:x", SELF_DECLARED)
    assert access.effective_source_token(record, multi) == token
    assert source_rank(access.effective_source(record, multi)) == source_rank(f"{token}:x") > 6
    # A token above claude is still demoted.
    assert access.effective_source_token(_record("api:x", SELF_DECLARED), multi) == "claude"


def _stored_source(text: str, field: str = "role") -> str:
    import re

    match = re.search(rf"field_sources:\n(?:.*\n)*?\s+{field}: '?([^'\n]+)'?", text)
    assert match, text
    return match.group(1)


def test_remote_user_write_is_stored_as_claude_and_never_becomes_tier_one(
    tmp_path, content_reader, multi
) -> None:
    """Write then incumbent: a demoted remote ``user:`` write must not outrank later claims."""
    from athenaeum.storage import load_entity_index
    from tests.test_corrections import _envelope, _fields_config, _write_page

    wiki = tmp_path / "wiki"
    _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
    fields = _fields_config(role={"shape": "scalar", "writers": ["w"]})
    cfg = {**multi, **fields}

    def go(source: str, label: dict[str, Any], value: str) -> str:
        envelope = _envelope(submitter="w")
        envelope["athenaeum_source"] = label
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "role",
            "value": value,
            "source": source,
            "observed_at": "2099-01-01T00:00:00Z",
        }
        result = corrections.process_correction_record(
            record,
            envelope,
            index=load_entity_index(wiki, reader=content_reader),
            store=facade_for(tmp_path, {"storage": {"history": "none"}}),
            registry_entities={},
            config=cfg,
        )
        return result.disposition

    # Step 1: a remote user claim into an empty field applies, and is stored as claude.
    assert go("user:ada", REMOTE_DECLARED, "v1") == "applied"
    text = (wiki / "p.md").read_text()
    assert _stored_source(text).startswith("claude:ada"), text
    # Step 2: later remote claims are ranked against claude, not tier 1.
    assert go("linkedin:x", REMOTE_DECLARED, "v2") == "applied"
    assert "role: v2" in (wiki / "p.md").read_text()


def test_local_operator_user_write_stores_and_ranks_tier_one(
    tmp_path, content_reader, multi
) -> None:
    from athenaeum.storage import load_entity_index
    from tests.test_corrections import _envelope, _fields_config, _write_page

    wiki = tmp_path / "wiki"
    _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
    cfg = {**multi, **_fields_config(role={"shape": "scalar", "writers": ["w"]})}

    def go(source: str, label: dict[str, Any], value: str) -> str:
        envelope = _envelope(submitter="w")
        envelope["athenaeum_source"] = label
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "role",
            "value": value,
            "source": source,
            "observed_at": "2099-01-01T00:00:00Z",
        }
        return corrections.process_correction_record(
            record,
            envelope,
            index=load_entity_index(wiki, reader=content_reader),
            store=facade_for(tmp_path, {"storage": {"history": "none"}}),
            registry_entities={},
            config=cfg,
        ).disposition

    assert go("user:ada", LOCAL_ACCOUNT, "v1") == "applied"
    text = (wiki / "p.md").read_text()
    assert _stored_source(text).startswith("user:ada"), text
    assert go("linkedin:x", REMOTE_DECLARED, "v2") != "applied"
    assert go("api:crm", REMOTE_DECLARED, "v2") != "applied"
    assert "role: v1" in (wiki / "p.md").read_text()
