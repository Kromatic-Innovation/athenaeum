# SPDX-License-Identifier: Apache-2.0
"""One read seam: a pointer becomes a value only in ``store.vault.resolve`` (athenaeum#3524).

The storage epic's privacy decision allows one place where a pointer is turned
back into a value, applied at a delivery edge for a caller who asks; a read made
by the pipeline never reveals. These tests pin that seam: no second resolver, one
decision and one audit ledger, indistinguishable refusals, nothing revealed ever
reaches the index, and revealed text is never accepted by a write.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from athenaeum.request_context import Caller, RequestContext, acting_as
from athenaeum.storage import facade_for, local
from athenaeum.storage.screen import ScreeningError
from tests.storage.facade_support import _store_locations, facade  # noqa: F401
from tests.storage.test_screening import NOTE, ROUTED, SentinelClassifier, config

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

SRC = Path(__file__).resolve().parents[2] / "src" / "athenaeum"

ALICE = RequestContext(principal=("https://iss.example", "alice"), transport="mcp")
BOB = RequestContext(principal=("https://iss.example", "bob"), transport="mcp")


def _config() -> dict[str, Any]:
    cfg = config()
    cfg["sensitivity"] = {
        "classes": {
            "pii": {
                "recognizers": ["email"],
                "read_policy": {"access": "personal", "audience": ["reader"]},
            }
        }
    }
    return cfg


def _world(tmp_path: Path) -> tuple[Any, str]:
    """A store where only Alice holds the vault and the audience; a page holding a pointer."""
    store = facade(
        tmp_path,
        _config(),
        classifier=SentinelClassifier(),
        vault_read_allowed=lambda caller, location: caller == ALICE,
        class_read_policy_unrestricted=True,
    )
    with acting_as(Caller.system("cli")):
        store.pages.put("p.md", NOTE.encode())
        text = store.pages.read("p.md").decode()
    assert "[sensitive:pii:" in text and ROUTED not in text
    return store, text


def _read_rows(tmp_path: Path) -> list[dict[str, Any]]:
    rows = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    return [r for r in rows if r["op"] == "read" and r["location"] == "vault"]


# -- 1. no second resolver ------------------------------------------------------------

#: Names that must not exist anywhere in the package: the second resolver and the
#: second gate (athenaeum#3524).
_LEGACY_NAMES = (
    "resolve_pointers_in_text",
    "resolve_sensitive_record",
    "VaultReadGate",
    "vault_read_gate",
)

#: Reads of a vault record allowed outside ``storage/``, by file and function. Empty:
#: the legacy routed-value writer's collision probe moved into the storage package as
#: ``storage.free_or_matching_record_id`` (athenaeum#3775).
_VAULT_READ_ALLOWED: frozenset[tuple[str, str]] = frozenset()


def _outside_storage() -> list[Path]:
    return [p for p in sorted(SRC.rglob("*.py")) if "storage" not in p.relative_to(SRC).parts[:-1]]


def test_no_caller_outside_storage_resolves_a_pointer() -> None:
    sources = {p: p.read_text(encoding="utf-8") for p in sorted(SRC.rglob("*.py"))}
    # The wording of older pointers names the function. ``markers`` holds that text to
    # recognise them on pages (athenaeum#3999), once, and calls nothing by the name.
    older = "resolve via athenaeum.sensitivity_routing.resolve_sensitive_record()]"
    markers = SRC / "storage" / "markers.py"
    assert sources[markers].count(older) == 1
    sources_without = {**sources, markers: sources[markers].replace(older, "")}
    for name in _LEGACY_NAMES:
        assert [p.name for p, t in sources_without.items() if name in t] == [], name

    found: list[str] = []
    for path in _outside_storage():
        tree = ast.parse(sources[path])
        for func in ast.walk(tree):
            # a pointer pattern used to substitute or search a text for pointers
            if isinstance(func, ast.Call) and isinstance(func.func, ast.Attribute):
                owner = ast.unparse(func.func.value)
                if owner.endswith("POINTER_RE") and func.func.attr in {
                    "sub",
                    "subn",
                    "finditer",
                    "findall",
                    "search",
                }:
                    found.append(f"{path.name}:{func.lineno} {owner}.{func.func.attr}")
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in ast.walk(fn):
                if isinstance(call, ast.Call):
                    callee = ast.unparse(call.func)
                    if (
                        callee.endswith("value_from_vault_body")
                        and (
                            path.name,
                            fn.name,
                        )
                        not in _VAULT_READ_ALLOWED
                    ):
                        found.append(f"{path.name}:{call.lineno} {fn.name} reads a vault record")
    assert found == []

    # the two delivery edges go through the one seam
    for edge in ("recall_service.py", "_cmd_query.py"):
        assert ".vault.read_page(" in sources[SRC / edge], edge


# -- 2. an entitled caller who asks gets the value, with one audit row ----------------


def test_entitled_caller_with_request_gets_the_value_and_one_audit_row(tmp_path: Path) -> None:
    store, text = _world(tmp_path)
    before = len(_read_rows(tmp_path))
    with acting_as(ALICE):
        revealed = store.vault.resolve(text)
    assert ROUTED in revealed
    rows = _read_rows(tmp_path)[before:]
    assert len(rows) == 1 and rows[0]["outcome"] == "granted"
    assert rows[0]["principal"] == ALICE.label()
    assert ROUTED not in str(local.ledger("access_audit", cache_dir=tmp_path / "cache").read())


# -- 3. denied, missing and mismatched are indistinguishable --------------------------


def test_denied_missing_and_mismatched_are_indistinguishable(tmp_path: Path) -> None:
    store, text = _world(tmp_path)
    pointer = re.search(r"\[sensitive:pii:([0-9a-f]{32}) [^\]]*\]", text)
    assert pointer
    record_id = pointer.group(1)
    missing = text.replace(record_id, "0" * 32)
    mismatched = text.replace("[sensitive:pii:", "[sensitive:tokenish:")

    with acting_as(BOB):
        denied_result = store.vault.resolve(text)
    with acting_as(ALICE):
        missing_result = store.vault.resolve(missing)
        mismatched_result = store.vault.resolve(mismatched)
        assert store.vault.resolve(text) != text  # Alice is entitled: the control

    # each answer is the pointer text exactly as it was handed in
    assert denied_result == text
    assert missing_result == missing
    assert mismatched_result == mismatched
    assert all(ROUTED not in r for r in (denied_result, missing_result, mismatched_result))


# -- 4. the pipeline never reveals, whoever the caller is -----------------------------


@pytest.mark.parametrize("name", ["scheduled", "librarian"])
def test_pipeline_read_never_reveals_for_the_owner(tmp_path: Path, name: str) -> None:
    store, text = _world(tmp_path)
    with acting_as(Caller.system("cli")):
        assert ROUTED in store.vault.resolve(text)  # the command line asking is a delivery edge
    with acting_as(RequestContext.system(name)):
        compile_input = store.pages.read("p.md").decode()
        assert store.vault.resolve(compile_input) == compile_input
        assert "[sensitive:pii:" in compile_input and ROUTED not in compile_input
        pointer = re.search(r"sensitive:pii:([0-9a-f]{32})", compile_input)
        assert pointer and store.vault.read("pii", pointer.group(1)) is None


# -- 5. the index and the embeddings never hold a revealed value ----------------------

#: What an index holds in place of a pointer, which names its record.
WITHHELD = "[sensitive:pii — value withheld]"


def _record_id(text: str) -> str:
    pointer = re.search(r"\[sensitive:pii:([0-9a-f]{32})", text)
    assert pointer
    return pointer.group(1)


def test_index_holds_no_revealed_value(tmp_path: Path) -> None:
    """The FTS5 half, with no vector extra installed (the macOS storage job has none)."""
    from athenaeum import search

    store, text = _world(tmp_path)
    wiki = tmp_path / "knowledge" / "wiki"
    cache = tmp_path / "cache"
    with acting_as(ALICE):
        assert ROUTED in store.vault.resolve(text)  # a delivery edge that reveals
        search.build_fts5_index(_real_store(wiki.parent), cache, incremental=False)
    index_bytes = b"".join(p.read_bytes() for p in cache.rglob("*") if p.is_file())
    assert ROUTED.encode() not in index_bytes
    assert WITHHELD.encode() in index_bytes and _record_id(text).encode() not in index_bytes


def test_index_and_embeddings_hold_no_revealed_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("chromadb")  # the vector handoff needs the vector extra
    from athenaeum import search

    store, text = _world(tmp_path)
    wiki = tmp_path / "knowledge" / "wiki"
    cache = tmp_path / "cache"

    embedded: list[str] = []
    real_add = search.VectorBackend._add_records

    class Recording:
        """Keeps what a collection is handed, in place of embedding it."""

        def add(self, *, ids: Any, documents: Any, metadatas: Any) -> None:
            embedded.extend([*ids, *documents, *(str(m) for m in metadatas)])

    def spy(self: Any, collection: Any, records: Any, *args: Any) -> None:
        real_add(self, Recording(), records, *args)  # the ids of pointers are taken out in it

    monkeypatch.setattr(search.VectorBackend, "_add_records", spy)

    with acting_as(ALICE):
        assert ROUTED in store.vault.resolve(text)  # a delivery edge that reveals
        search.build_fts5_index(_real_store(wiki.parent), cache, incremental=False)
        search.build_vector_index(_real_store(wiki.parent), cache, incremental=False)
        assert ROUTED in store.vault.resolve(text)

    index_bytes = b"".join(p.read_bytes() for p in cache.rglob("*") if p.is_file())
    assert ROUTED.encode() not in index_bytes
    assert WITHHELD.encode() in index_bytes and _record_id(text).encode() not in index_bytes
    assert embedded and not any(ROUTED in part for part in embedded)
    assert any(WITHHELD in part for part in embedded)
    assert not any(_record_id(text) in part for part in embedded)


# -- 6. revealed text cannot be written back ------------------------------------------


def test_revealed_text_cannot_be_written_back(tmp_path: Path) -> None:
    store, text = _world(tmp_path)
    with acting_as(ALICE):
        revealed = store.vault.resolve(text)
    assert ROUTED in revealed
    edited = revealed + "\n- and one more thing\n"
    with acting_as(Caller.system("cli")):
        for write in (
            lambda: store.pages.put("p.md", edited.encode()),
            lambda: store.pages.put("copy.md", revealed.encode()),
            lambda: store.raw.put("sessions/again.md", edited.encode()),
            lambda: store.pages.append("p.md", revealed.encode()),
        ):
            with pytest.raises(ScreeningError) as err:
                write()
            assert ROUTED not in str(err.value)
        assert store.pages.read("p.md").decode() == text  # the page is untouched
        assert store.pages.stat("copy.md") is None
        store.pages.put("p.md", text.encode())  # the text as delivered with pointers is fine


# -- 7. the served store's class decision (Quine review of PR athenaeum#3776) ---------


@pytest.mark.parametrize("unrestricted", [True, False])
def test_the_served_store_applies_the_class_policy_without_widening(
    tmp_path: Path, unrestricted: bool
) -> None:
    """``create_server`` opens its store with the class read-policy check skipped.

    The served store's own access decision is the gate, so the class check answers
    exactly ``class_read_authorized(cls, config, unrestricted=...)`` for a request
    principal: the check is skipped on the served store and applies on any other.
    """
    from athenaeum.mcp_server import create_server
    from athenaeum.sensitivity_routing import class_read_authorized

    cfg = _config()
    (tmp_path / "raw").mkdir()
    (tmp_path / "wiki").mkdir()
    server = create_server(
        facade_for(tmp_path, cfg),
        cache_dir=tmp_path / "cache",
        config=cfg,
    )
    store = server.store  # type: ignore[attr-defined]
    if not unrestricted:
        store = facade(tmp_path / "plain", cfg, classifier=SentinelClassifier())
    for request in (ALICE, BOB):
        assert store._class_read_allowed(request, "pii") is class_read_authorized(
            "pii", cfg, unrestricted=unrestricted
        )
    assert store._class_read_allowed(ALICE, "no-such-class") is False


def _calls_by_function(path: Path, predicate: Any) -> set[str]:
    """``"<file>::<enclosing function>"`` for each call in *path* that *predicate* accepts."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()

    def walk(node: ast.AST, enclosing: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = enclosing
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                name = child.name
            if isinstance(child, ast.Call) and predicate(child.func):
                found.add(f"{path.relative_to(SRC).as_posix()}::{name}")
            walk(child, name)

    walk(tree, "<module>")
    return found


def test_only_the_delivery_edges_consult_the_class_policy() -> None:
    """The store's class policy is read by ``VaultSpace.read``, reached only from the edges, and
    by ``VaultSpace.may_show``, which reads no value (athenaeum#4510).

    The class policy therefore decides nothing for recall, or for decision or
    listing reads of a field-correction question: those ask ``vault.read_check()`` /
    ``may_read``, the location authorizer,
    which the class policy does not change.
    """

    def class_check(func: ast.expr) -> bool:
        return isinstance(func, ast.Attribute) and func.attr == "_class_read_allowed"

    def vault_value_read(func: ast.expr) -> bool:
        return (
            isinstance(func, ast.Attribute)
            and func.attr in ("read", "resolve", "read_page")
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "vault"
        )

    class_checks: set[str] = set()
    value_reads: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        class_checks |= _calls_by_function(path, class_check)
        if "storage" not in path.relative_to(SRC).parts:
            value_reads |= _calls_by_function(path, vault_value_read)
    assert class_checks == {"storage/facade.py::read", "storage/facade.py::may_show"}
    assert value_reads == {
        "recall_service.py::entity_read",
        "_cmd_query.py::_read_entity_to_stdout",
        # The owner's list of open decisions, with include_sensitive only (athenaeum#4000).
        "privacy_questions.py::values_asked_about",
        # The decision list shows a local caller the values its questions point at.
        "queue_privacy.py::revealed",
    }


# -- the legacy writer's collision probe runs inside storage (athenaeum#3775) ---------


def _put_record(vault: Path, record_id: str, value: str) -> None:
    from athenaeum.storage import screen

    vault.mkdir(parents=True, exist_ok=True)
    (vault / f"{record_id}.md").write_text(
        screen.render_vault_record(
            record_id=record_id, sensitivity_class="pii", source_ref="raw/x.md", value=value
        ),
        encoding="utf-8",
    )


def test_collision_probe_answers_free_or_holding_with_an_id_never_the_value(
    tmp_path: Path,
) -> None:
    from athenaeum.storage import free_or_matching_record_id, screen

    vault = tmp_path / "vault"
    base = "a" * 32
    # absent vault directory, then absent record: the base id is free
    assert free_or_matching_record_id(vault, base, "v1") == base
    _put_record(vault, base, "v1")
    # the record already holds this value: the same id, so a retry converges
    assert free_or_matching_record_id(vault, base, "v1") == base
    # a different value takes the next deterministic id, and the answer is only an id
    second = screen.next_record_id(base, 1)
    answer = free_or_matching_record_id(vault, base, "v2")
    assert answer == second and "v1" not in answer and "v2" not in answer
    _put_record(vault, second, "v2")
    assert free_or_matching_record_id(vault, base, "v2") == second


def test_collision_probe_returns_none_when_every_candidate_is_taken(tmp_path: Path) -> None:
    from athenaeum.storage import free_or_matching_record_id, screen

    vault = tmp_path / "vault"
    base = "b" * 32
    for probe in range(screen._MAX_ID_PROBES):
        _put_record(vault, screen.next_record_id(base, probe), f"other-{probe}")
    assert free_or_matching_record_id(vault, base, "mine") is None


def test_legacy_writer_fails_closed_when_the_probe_finds_no_id(tmp_path: Path) -> None:
    from athenaeum import sensitivity_routing
    from athenaeum.storage import screen, value_routing

    vault = tmp_path / "vault"
    base = "c" * 32
    for probe in range(screen._MAX_ID_PROBES):
        _put_record(vault, screen.next_record_id(base, probe), f"other-{probe}")
    with pytest.raises(sensitivity_routing.SensitivityRoutingError, match="failing closed"):
        value_routing._collision_free_record_id(base, value="mine", vault=vault)
