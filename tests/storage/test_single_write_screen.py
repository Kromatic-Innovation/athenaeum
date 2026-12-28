# SPDX-License-Identifier: Apache-2.0
"""One write-side screen, owned by the storage package (athenaeum#3523).

The legacy screen in :mod:`athenaeum.sensitivity_routing` is gone. Value routing
on intake and the compile run's in-memory read screen live in
:mod:`athenaeum.storage.value_routing`; the pointer, discard marker and vault record
formats are defined once, in :mod:`athenaeum.storage.markers`. All values are
synthetic markers.
"""

from __future__ import annotations

import ast
import gc
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum import sensitivity_routing
from athenaeum.compile_file import process_one
from athenaeum.init import init_knowledge_dir
from athenaeum.mcp_server import remember_write
from athenaeum.models import RawFile
from athenaeum.storage import facade_for
from tests.store_support import wiki_index, wiki_store

SRC = Path(__file__).resolve().parents[2] / "src" / "athenaeum"
FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "single_write_screen_3523"
    / "remember_round_trip.json"
)

_REMOVED = ("route_sensitive_values", "screen_intake_content", "screen_raw_for_compile")


def _modules() -> list[tuple[Path, ast.Module]]:
    return [(p, ast.parse(p.read_text(encoding="utf-8"))) for p in sorted(SRC.rglob("*.py"))]


def _called_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def test_no_caller_outside_storage_routes_a_value() -> None:
    storage_dir = SRC / "storage"
    calls: list[str] = []
    defined: list[str] = []
    for path, tree in _modules():
        rel = path.relative_to(SRC).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _called_name(node) in _REMOVED:
                if storage_dir not in path.parents:
                    calls.append(f"{rel}:{node.lineno}")
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in _REMOVED:
                defined.append(f"{rel}:{node.lineno}")
    assert calls == [], f"a caller outside storage still routes a value: {calls}"
    assert defined == [], f"a removed legacy screen is still defined: {defined}"
    for name in _REMOVED:
        assert not hasattr(sensitivity_routing, name), name


#: Each format, by the names it has ever been defined under.
_FORMATS: dict[str, frozenset[str]] = {
    "pointer text": frozenset({"pointer_text", "_pointer_text"}),
    "discard marker": frozenset({"discard_marker", "_discard_marker"}),
    "vault record renderer": frozenset({"render_vault_record", "_render_vault_record"}),
}


def test_formats_are_defined_once() -> None:
    where: dict[str, list[str]] = {name: [] for name in [*_FORMATS, "pointer pattern"]}
    for path, tree in _modules():
        rel = path.relative_to(SRC).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for fmt, names in _FORMATS.items():
                    if node.name in names:
                        where[fmt].append(rel)
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and _called_name(node.value) == "compile"
            ):
                targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
                if any(t.lstrip("_") == "POINTER_RE" for t in targets):
                    where["pointer pattern"].append(rel)
    for fmt, modules in where.items():
        assert len(modules) == 1, f"{fmt} is defined in {modules}"
    # By content too: no other module spells a format out under another name.
    found = {
        path.relative_to(SRC).as_posix(): hits
        for path, tree in _modules()
        if path != MARKERS
        and (hits := _format_content(tree, allow_namespace=path == VAULT_RECORDS))
    }
    assert found == {}, f"a routed-value format is spelled outside storage/markers.py: {found}"


MARKERS = SRC / "storage" / "markers.py"
VAULT_RECORDS = SRC / "storage" / "vault_records.py"

#: Text only a routed-value format contains: the pointer, the discard marker, the vault
#: record body and the field record-id derivation.
_FORMAT_PHRASES = (
    "— value withheld",
    "include_sensitive=true to resolve",
    "value not stored (discarded)",
    "routed off raw intake",
    "|field|",
)
_NAMESPACE = "6f2b8b53-7c2e-4f1a-9b0e-6a2d6a9b6d1a"
#: The re functions that take a pattern first.
_RE_CALLS = frozenset(
    {"compile", "fullmatch", "match", "search", "findall", "finditer", "sub", "subn", "split"}
)


def test_the_scanned_formats_are_still_in_markers() -> None:
    source = MARKERS.read_text(encoding="utf-8")
    stale = [p for p in (*_FORMAT_PHRASES, _NAMESPACE) if p not in source]
    assert stale == [], f"the scan looks for text storage/markers.py no longer holds: {stale}"


def _strings(node: ast.AST) -> list[str]:
    """The literal text pieces of *node* (a string, or an f-string's constant parts)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        return [s for part in node.values for s in _strings(part)]
    return []


def _names_pointer_prefix(node: ast.AST) -> bool:
    return any(
        (isinstance(n, ast.Name) and n.id == "POINTER_PREFIX")
        or (isinstance(n, ast.Attribute) and n.attr == "POINTER_PREFIX")
        for n in ast.walk(node)
    )


def _is_re_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute):
        return isinstance(func.value, ast.Name) and func.value.id == "re" and func.attr in _RE_CALLS
    return isinstance(func, ast.Name) and func.id == "compile"


def _names_namespace(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id.lstrip("_") == "RECORD_ID_NAMESPACE") or (
        isinstance(node, ast.Attribute) and node.attr.lstrip("_") == "RECORD_ID_NAMESPACE"
    )


def _format_content(tree: ast.AST, *, allow_namespace: bool = False) -> list[str]:
    """Where *tree* spells a routed-value format out: pointer or marker text, the vault
    record body, the record-id namespace (its literal, or a use of its name unless
    *allow_namespace*), the field id derivation, or a pointer regex in any ``re`` call."""
    docstrings = {
        id(n.value)
        for n in ast.walk(tree)
        if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
    }
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Constant, ast.JoinedStr)) and id(node) not in docstrings:
            for text in _strings(node):
                hits += [f"{node.lineno}: {p!r}" for p in _FORMAT_PHRASES if p in text]
                if _NAMESPACE in text:
                    hits.append(f"{node.lineno}: record-id namespace")
        if _names_namespace(node) and not allow_namespace:
            hits.append(f"{node.lineno}: record-id namespace")
        if isinstance(node, ast.Call) and _is_re_call(node) and node.args:
            pattern = node.args[0]
            if any("sensitive:" in s for s in _strings(pattern)) or _names_pointer_prefix(pattern):
                hits.append(f"{node.lineno}: pointer regex")
    return sorted(set(hits))


@pytest.mark.parametrize(
    "planted",
    [
        'def p(c, r):\n    return f"[sensitive:{c}:{r} — value withheld; read it]"\n',
        'import uuid\nNS = uuid.UUID("6f2b8b53-7c2e-4f1a-9b0e-6a2d6a9b6d1a")\n',
        'import re\nOTHER = re.compile(r"\\[sensitive:([a-z]+)")\n',
        'import re\nP = "x"\nOTHER = re.compile(rf"\\[{POINTER_PREFIX}:x")\n',
        'import re\nOTHER = re.fullmatch(r"\\[sensitive:([a-z]+)", "x")\n',
        'import re\nOTHER = re.sub(rf"\\[{POINTER_PREFIX}:x", "", "y")\n',
        "import uuid\nimport m\nX = uuid.uuid5(m.RECORD_ID_NAMESPACE, 'a')\n",
        'def f(b, k):\n    return f"{b}|field|{k}"\n',
        'M = "[x — value not stored (discarded)]"\n',
    ],
)
def test_the_format_scan_catches_a_format_spelled_elsewhere(planted: str) -> None:
    assert _format_content(ast.parse(planted)), planted


# ---------------------------------------------------------------------------
# The compile read
# ---------------------------------------------------------------------------

EMAIL = "zz-compile-3523@example.invalid"
ROUTING_ON: dict[str, Any] = {
    "sensitivity": {"routing": {"enabled": True}},
    "storage": {"routes": [{"sensitivity_class": "pii", "to": ["excluded"]}]},
}


def _client() -> MagicMock:
    classify = MagicMock()
    classify.content = [MagicMock(text=json.dumps([]))]
    client = MagicMock()
    client.messages.create.return_value = classify
    return client


def _compile(raw_path: Path, wiki_root: Path, reader: Any) -> MagicMock:
    client = _client()
    timestamp, _, rest = raw_path.name.partition("-")
    raw = RawFile(
        path=raw_path,
        source="sessions",
        timestamp=timestamp,
        uuid8=rest.removesuffix(".md"),
        reader=reader,
    )
    process_one(
        raw,
        wiki_index(wiki_root, reader=reader),
        wiki_store(wiki_root),
        client,
        valid_types=["reference"],
        valid_tags=[],
        valid_access=["internal"],
        config=ROUTING_ON,
    )
    return client


def test_compile_never_reads_an_unadopted_raw_file(tmp_path: Path, content_reader) -> None:
    kb = tmp_path / "knowledge"
    init_knowledge_dir(kb)
    raw_dir = kb / "raw" / "sessions"
    raw_dir.mkdir(parents=True, exist_ok=True)
    dropped = f"Reach {EMAIL} for a quote.\n"
    raw_path = raw_dir / "20261215T100000Z-abcdef12.md"
    # Dropped by an outside program: never written through a store, never adopted.
    raw_path.write_text(dropped, encoding="utf-8")

    client = _compile(raw_path, kb / "wiki", content_reader)
    handed = str(client.messages.create.call_args_list)
    assert client.messages.create.call_count >= 1
    assert EMAIL not in handed
    assert "[sensitive:pii:" in handed
    # The read screen works in memory: the dropped file is not rewritten by compile.
    assert raw_path.read_text(encoding="utf-8") == dropped

    # Counter-example: the same file after adoption is read, and it is the screened
    # text the store adopted that the model sees.
    from athenaeum.storage.facade import open_store

    gc.collect()
    store = open_store(ROUTING_ON, kb)
    report = store.raw.adopt()
    assert "sessions/20261215T100000Z-abcdef12.md" in report.adopted
    adopted = raw_path.read_text(encoding="utf-8")
    assert EMAIL not in adopted and "[sensitive:pii:" in adopted
    del store

    client = _compile(raw_path, kb / "wiki", content_reader)
    handed = str(client.messages.create.call_args_list)
    assert client.messages.create.call_count >= 1
    assert EMAIL not in handed
    assert re.search(r"\[sensitive:pii:[0-9a-f]{32} ", handed)


# ---------------------------------------------------------------------------
# The intake write
# ---------------------------------------------------------------------------

#: The configuration the fixture was recorded with (on the base, before this change).
ROUND_TRIP_CFG: dict[str, Any] = {
    "sensitivity": {"routing": {"enabled": True}},
    "storage": {
        "adapters": {
            "vault": {
                "backing_store": "markdown",
                "surface_root": "vault",
                "corpus_policy": {"embedded": False, "recallable": False, "merge_eligible": False},
                "sensitive": True,
            }
        },
        "routes": [
            {"sensitivity_class": "pii", "to": ["vault"]},
            {"page_type": "reference", "fields": ["routed_field"], "to": ["vault"]},
        ],
    },
}


def _normalised(text: str) -> str:
    return re.sub(r"^created: .*$", "created: <today>", text, flags=re.M)


def test_remember_then_recall_round_trip_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    kb = tmp_path / "knowledge"
    init_knowledge_dir(kb)
    result = remember_write(
        facade_for(kb, ROUND_TRIP_CFG),
        fixture["content"],
        "sessions",
        sources="user-stated:test",
        config=ROUND_TRIP_CFG,
    )
    assert result.startswith("Saved to "), result
    raw_files = sorted(p for p in (kb / "raw" / "sessions").rglob("*") if p.is_file())
    assert len(raw_files) == 1
    assert _normalised(raw_files[0].read_text(encoding="utf-8")) == fixture["raw"]
    vault = {
        p.relative_to(kb / "vault").as_posix(): _normalised(p.read_text(encoding="utf-8"))
        for p in sorted((kb / "vault").rglob("*.md"))
    }
    assert vault == fixture["vault"]
