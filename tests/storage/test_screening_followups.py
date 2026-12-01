# SPDX-License-Identifier: Apache-2.0
"""Follow-ups to screening behind the storage facade (athenaeum#3457).

Ledger free text, ``raw.append`` listing, the vault join's default read policy,
an empty-branch push, parity with the legacy screen, and the raw-screening
equality test's out-of-corpus branches.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum import raw_screening, sensitivity_routing
from athenaeum.audit_log import record_sensitive_read  # noqa: F401
from athenaeum.request_context import Caller, RequestContext, acting_as
from athenaeum.sensitivity import SensitivityMatch, register_recognizer
from athenaeum.storage import ledger_text
from athenaeum.storage import screen as screen_mod
from athenaeum.storage.backends import files as files_mod
from athenaeum.storage.backends.git import PushResult
from athenaeum.storage.facade import open_store
from athenaeum.storage.routing import available_adapters  # noqa: F401
from athenaeum.storage.screen import ScreeningError
from athenaeum.vault_read_gate import VaultReadGate, caller_vault_read_check
from tests.storage.facade_support import (  # noqa: F401
    RecordingAuthorizer,
    _store_locations,
    facade,
)
from tests.storage.test_screening import (
    NOTE,
    PRIVATE,
    ROUTED,
    SentinelClassifier,
    _identity,  # noqa: F401
    config,
    git,
    git_store,
)


@pytest.fixture
def owner() -> Any:
    with acting_as(Caller.system("cli")):
        yield


SRC = Path(__file__).resolve().parents[2] / "src" / "athenaeum"


def line(**record: Any) -> bytes:
    return (json.dumps(record) + "\n").encode()


# -- 1. ledgers --------------------------------------------------------------------


def test_a_declared_free_text_field_of_a_ledger_is_screened(tmp_path: Path, owner: Any) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    store.ledgers.append(
        "_drops.jsonl", line(ts="t", stage="s", excerpt=f"saw {PRIVATE} and {ROUTED}")
    )
    text = store.ledgers.read("_drops.jsonl").decode()
    assert PRIVATE not in text and ROUTED not in text
    assert "[sensitive:pii:" in text and "[sensitive:tokenish" in text
    record = json.loads(text)
    assert record["ts"] == "t" and record["stage"] == "s"


def test_a_ledger_field_that_is_not_declared_free_text_refuses_a_private_value(
    tmp_path: Path, owner: Any
) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    with pytest.raises(ScreeningError) as err:
        store.ledgers.append("_drops.jsonl", line(ts="t", stage=PRIVATE, excerpt="fine"))
    assert PRIVATE not in str(err.value)
    assert store.ledgers.stat("_drops.jsonl") is None  # nothing was written


def test_a_ledger_with_no_declaration_carries_no_free_text(tmp_path: Path, owner: Any) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    assert ledger_text.free_text_fields("_note_corrections_applied.jsonl") == frozenset()
    store.ledgers.append("_note_corrections_applied.jsonl", line(batch_id="b", records_total=3))
    with pytest.raises(ScreeningError):
        store.ledgers.append("_note_corrections_applied.jsonl", line(batch_id=ROUTED))
    with pytest.raises(ScreeningError):
        store.ledgers.append("_never_heard_of.jsonl", line(anything={"nested": [PRIVATE]}))


def test_nested_values_of_a_declared_field_are_screened(tmp_path: Path, owner: Any) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    store.ledgers.append(
        "_verdicts/2026-01.jsonl",
        line(pair=["a", "b"], verdict="same", stale_reason=[f"x {PRIVATE}", {"k": ROUTED}]),
    )
    text = store.ledgers.read("_verdicts/2026-01.jsonl").decode()
    assert PRIVATE not in text and ROUTED not in text


def test_a_ledger_put_and_a_transaction_are_screened_like_an_append(
    tmp_path: Path, owner: Any
) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    store.ledgers.put("_drops.jsonl", line(excerpt=PRIVATE))
    assert PRIVATE not in store.ledgers.read("_drops.jsonl").decode()
    with store.transaction() as txn:
        txn.put(
            "wiki-markdown-embedded",
            ledger_key("_quarantine.jsonl"),
            line(detail=PRIVATE),
            expect=None,
        )
    # the staged step was screened before it was held, so what was applied is clean
    assert PRIVATE not in store.ledgers.read("_quarantine.jsonl").decode()
    with pytest.raises(ScreeningError):
        store.ledgers.put("_drops.jsonl", b"not json\n")


def ledger_key(name: str) -> Any:
    from athenaeum.storage.backend import Key

    return Key("ledgers", name)


def test_a_binary_proof_in_the_ledgers_namespace_is_stored_as_given(
    tmp_path: Path, owner: Any
) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    proof = b"\x00\xff\xfe OpenTimestamps \x80"
    store.ledgers.put("_witness_anchors/proofs/abc.ots", proof)
    assert store.ledgers.read("_witness_anchors/proofs/abc.ots") == proof


def test_ledgers_are_untouched_with_no_classifier(tmp_path: Path, owner: Any) -> None:
    store = facade(tmp_path)
    raw = line(stage=PRIVATE)
    store.ledgers.append("_never_heard_of.jsonl", raw)
    assert store.ledgers.read("_never_heard_of.jsonl") == raw


def _ledger_names_in_source() -> set[str]:
    names: set[str] = set()
    for path in SRC.rglob("*.py"):
        for found in re.findall(
            r"""["']((?:_[A-Za-z0-9_]+/)?_?[A-Za-z0-9_-]+\.jsonl)["']""", path.read_text()
        ):
            names.add(found.rsplit("/", 1)[-1] if "/" in found else found)
    return names


def test_every_ledger_a_writer_names_is_declared_or_marked_text_free() -> None:
    """A new in-store ledger fails here until its author says what it carries."""
    declared = set(ledger_text.LEDGER_FREE_TEXT) | set(ledger_text.LEDGERS_WITHOUT_FREE_TEXT)
    in_store = {
        name
        for name in _ledger_names_in_source()
        if files_mod.wiki_class(name) == "ledgers" and name not in ledger_text.OUT_OF_STORE_LEDGERS
    }
    missing = sorted(n for n in in_store if ledger_text.canonical(n) not in declared)
    assert not missing, f"declare free_text fields (or none) for: {missing}"
    both = set(ledger_text.LEDGER_FREE_TEXT) & set(ledger_text.LEDGERS_WITHOUT_FREE_TEXT)
    assert not both


# -- 2. raw.append keeps the file listed ---------------------------------------------


def test_a_raw_append_keeps_the_file_listed(tmp_path: Path, owner: Any) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    store.raw.append("sessions/log.md", b"- first\n")
    store.raw.append("sessions/log.md", b"- second\n")
    assert [x.meta.key.name for x in store.raw.list()] == ["sessions/log.md"]
    assert store.raw.unadopted() == []
    assert store.raw.read("sessions/log.md") == b"- first\n- second\n"


def test_a_value_split_across_raw_appends_is_screened_whole(tmp_path: Path, owner: Any) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    half = len(PRIVATE) // 2
    store.raw.append("sessions/log.md", f"- tok {PRIVATE[:half]}".encode())
    store.raw.append("sessions/log.md", f"{PRIVATE[half:]} end\n".encode())
    text = store.raw.read("sessions/log.md").decode()
    assert PRIVATE not in text and "[sensitive:tokenish" in text
    assert [x.meta.key.name for x in store.raw.list()] == ["sessions/log.md"]


def test_a_raw_append_stamps_only_screened_bytes_once(tmp_path: Path, owner: Any) -> None:
    from tests.storage.test_screening import RecordingStamper

    stamper = RecordingStamper()
    store = facade(tmp_path, config(), classifier=SentinelClassifier(), stamper=stamper)
    store.raw.append("sessions/log.md", NOTE.encode())
    assert len(stamper.seen) == 1 and PRIVATE.encode() not in stamper.seen[0][2]


def test_an_append_to_a_dropped_file_adopts_it_or_refuses(tmp_path: Path, owner: Any) -> None:
    store, root, _ = git_store(tmp_path, classifier=SentinelClassifier())
    (root / "raw" / "dropped").mkdir(parents=True)
    (root / "raw" / "dropped" / "x.md").write_text(NOTE)
    assert store.raw.unadopted() == ["dropped/x.md"]
    store.raw.append("dropped/x.md", b"- more\n")
    assert store.raw.unadopted() == []  # the whole file was screened, so it is adopted
    text = store.raw.read("dropped/x.md").decode()
    assert PRIVATE not in text and ROUTED not in text and text.endswith("- more\n")
    home = store.history("wiki-markdown-embedded")
    home.snapshot("after")
    assert "raw/dropped/x.md" in git(root, "ls-tree", "-r", "--name-only", "HEAD")


def test_an_append_to_a_file_that_cannot_be_screened_leaves_it_held(
    tmp_path: Path, owner: Any
) -> None:
    cfg = config(extra_routes=[{"page_type": "contact", "to": []}])
    store, root, _ = git_store(tmp_path, classifier=SentinelClassifier())
    store = open_store(
        {**cfg, "storage": {**cfg["storage"], "history": "git"}},
        root,
        cache_dir=tmp_path / "cache",
        classifier=SentinelClassifier(),
    )
    (root / "raw" / "dropped").mkdir(parents=True)
    (root / "raw" / "dropped" / "c.md").write_text("---\ntype: contact\n---\nbody\n")
    with pytest.raises(ScreeningError):
        store.raw.append("dropped/c.md", b"more\n")
    assert store.raw.unadopted() == ["dropped/c.md"]
    assert (root / "raw" / "dropped" / "c.md").read_text().endswith("body\n")


# -- 3. the vault join applies the class read policy --------------------------------------


def vault_config() -> dict[str, Any]:
    cfg = config()
    cfg["sensitivity"] = {
        "classes": {"pii": {"recognizers": ["email"], "read_policy": {"access": "personal"}}}
    }
    return cfg


def _routed_pointer(store: Any) -> tuple[str, str]:
    store.raw.put("sessions/note.md", NOTE.encode())
    text = store.raw.read("sessions/note.md").decode()
    found = re.search(r"sensitive:pii:([0-9a-f]{32})", text)
    assert found
    return "pii", found.group(1)


def test_the_vault_join_applies_the_class_read_policy_by_default(tmp_path: Path) -> None:
    restricted = RequestContext(principal=("https://iss.example", "alice"), transport="mcp")
    store = facade(
        tmp_path,
        vault_config(),
        classifier=SentinelClassifier(),
        vault_read_allowed=lambda caller, location: True,
    )
    with acting_as(Caller.system("cli")):
        cls, rid = _routed_pointer(store)
        text = store.raw.read("sessions/note.md").decode()
        assert store.vault.read(cls, rid) == ROUTED  # the owner reads, as the CLI does
    with acting_as(restricted):
        # the location gate passes, and the class policy ("personal") still refuses
        assert store.vault.read(cls, rid) is None
        assert store.vault.resolve(text) == text
        # explicit authorized= is an additional check, never a way around the policy
        assert store.vault.read(cls, rid, authorized=lambda _c: True) is None


def test_a_caller_audience_provider_lets_a_granted_role_read(tmp_path: Path) -> None:
    cfg = vault_config()
    cfg["sensitivity"]["classes"]["pii"]["read_policy"] = {
        "access": "personal",
        "audience": ["reader"],
    }
    restricted = RequestContext(principal=("https://iss.example", "alice"), transport="mcp")
    other = RequestContext(principal=("https://iss.example", "bob"), transport="mcp")
    store = facade(
        tmp_path,
        cfg,
        classifier=SentinelClassifier(),
        vault_read_allowed=lambda caller, location: True,
        caller_audience=lambda caller: {"reader"} if caller == restricted else set(),
    )
    with acting_as(Caller.system("cli")):
        cls, rid = _routed_pointer(store)
    with acting_as(restricted):
        assert store.vault.read(cls, rid) == ROUTED
    with acting_as(other):
        assert store.vault.read(cls, rid) is None
    with acting_as(restricted):
        assert store.vault.read("nosuchclass", rid) is None


def test_a_class_policy_refusal_asks_no_location_and_audits_nothing(tmp_path: Path) -> None:
    asked: list[tuple[Any, str]] = []

    def predicate(caller: Any, location: str) -> bool:
        asked.append((caller, location))
        return True

    restricted = RequestContext(principal=("https://iss.example", "alice"), transport="mcp")
    store = facade(
        tmp_path, vault_config(), classifier=SentinelClassifier(), vault_read_allowed=predicate
    )
    with acting_as(Caller.system("cli")):
        cls, rid = _routed_pointer(store)
    with acting_as(restricted):
        asked.clear()
        assert store.vault.read(cls, rid) is None
    assert asked == []  # the policy runs before any location is asked, as in the legacy read


def test_the_sensitive_read_audit_matches_the_legacy_path(tmp_path: Path) -> None:
    """With ``caller_vault_read_check`` wired, a read audits exactly as the legacy join does."""
    from tests.test_vault_read_grant import ALICE, BOB, CONFIG, seed_two_vaults

    knowledge = seed_two_vaults(tmp_path / "knowledge")
    cfg = json.loads(json.dumps(CONFIG))
    cfg["sensitivity"] = {
        "routing": {"enabled": True},
        "classes": {
            "pii": {
                "recognizers": ["email"],
                "read_policy": {"access": "personal", "audience": ["reader"]},
            }
        },
    }
    rid = "0123456789abcdef0123456789abcdef"
    record = screen_mod.render_vault_record(
        record_id=rid, sensitivity_class="pii", source_ref="raw:raw/a.md", value="secret-value"
    )
    (knowledge / "vault_a" / "sensitivity" / "pii").mkdir(parents=True)
    (knowledge / "vault_a" / "sensitivity" / "pii" / f"{rid}.md").write_text(record)

    legacy_log, facade_log = tmp_path / "legacy.jsonl", tmp_path / "facade.jsonl"
    store = open_store(
        cfg,
        knowledge,
        cache_dir=tmp_path / "cache",
        vault_read_allowed=caller_vault_read_check(
            enforce=True,
            config=cfg,
            knowledge_root=knowledge,
            audit_log_path=facade_log,
            tool_name="storage",
        ),
        caller_audience=lambda caller: {"reader"},
    )

    def legacy(principal: tuple[str, str]) -> str | None:
        gate = VaultReadGate(
            principal,
            tool_name="storage",
            config=cfg,
            knowledge_root=knowledge,
            audit_log_path=legacy_log,
        )
        return sensitivity_routing.resolve_sensitive_record(
            "pii", rid, cfg, knowledge, caller_audience={"reader"}, vault_read_allowed=gate
        )

    outcomes = {}
    for who, principal in (("alice", ALICE), ("bob", BOB)):
        with acting_as(RequestContext(principal=principal, transport="mcp")):
            outcomes[who] = store.vault.read("pii", rid)
            assert outcomes[who] == legacy(principal)

    def audited(path: Path) -> list[tuple[Any, str, str]]:
        rows = [json.loads(r) for r in path.read_text().splitlines()]
        return [(tuple(r["principal"]), r["vault"], r["outcome"]) for r in rows]

    # One logical read is one audit row per log. Once the legacy join reads the record
    # through the storage seam (athenaeum#3250) the facade's gate audits that read too,
    # in the facade's log, so an allowed read can sit next to the facade read it is
    # compared with; the refusal is turned away by the join's own vault check first.
    rows = audited(facade_log)
    assert [row for i, row in enumerate(rows) if i == 0 or row != rows[i - 1]] == audited(
        legacy_log
    )
    assert [o for _, _, o in audited(legacy_log)] == ["granted", "denied"]
    assert "secret-value" not in facade_log.read_text()


# -- 4. push on an empty branch -----------------------------------------------------------


def test_push_on_a_branch_with_no_commits_returns_a_result(tmp_path: Path, owner: Any) -> None:
    store, root, remote = git_store(tmp_path)
    assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True).returncode
    result = store.sync("wiki-markdown-embedded").push()
    assert isinstance(result, PushResult) and not result.ok
    assert "no commits" in result.detail
    held = store.sync("wiki-markdown-embedded").push(exclude={"raw/x.md"})
    assert isinstance(held, PushResult) and not held.ok
    assert not git(remote, "branch", "--list").strip()


# -- 5. parity with the legacy screen -----------------------------------------------------


class FrontmatterRecogniser:
    """Matches nothing in text, and a frontmatter field the legacy path would see."""

    name = "zz-frontmatter-3457"
    seen: list[Any] = []

    def detect(self, *, text: str, frontmatter: Any) -> list[SensitivityMatch]:
        type(self).seen.append(None if frontmatter is None else dict(frontmatter))
        if frontmatter and frontmatter.get("flag") == "secret":
            return [SensitivityMatch(recognizer=self.name, value="x", span=(0, 1))]
        return []


@pytest.fixture
def frontmatter_recogniser() -> Any:
    register_recognizer(FrontmatterRecogniser(), replace=True)  # type: ignore[arg-type]
    FrontmatterRecogniser.seen = []
    yield FrontmatterRecogniser
    from athenaeum import sensitivity

    sensitivity._REGISTERED_RECOGNIZERS.pop(FrontmatterRecogniser.name, None)


def parity_config() -> dict[str, Any]:
    return {
        "storage": {
            "history": "none",
            "routes": [
                {"sensitivity_class": "marked", "to": []},
                {"sensitivity_class": "pii", "to": []},
            ],
        },
        "sensitivity": {
            "routing": {"enabled": True},
            "classes": {
                "marked": {
                    "recognizers": [FrontmatterRecogniser.name],
                    "read_policy": {"access": "personal"},
                }
            },
        },
    }


def test_the_facade_passes_the_legacy_frontmatter_to_a_recogniser(
    tmp_path: Path, owner: Any, frontmatter_recogniser: Any
) -> None:
    cfg = parity_config()
    note = "---\ntype: note\nflag: secret\n---\nbody text\n"
    legacy = sensitivity_routing.route_sensitive_values(
        raw_ref="raw:raw/a.md",
        text="body text\n",
        frontmatter={"type": "note", "flag": "secret"},
        config=cfg,
        knowledge_root=tmp_path / "legacy",
    )
    assert legacy.startswith("[sensitive:marked")  # the recogniser saw the frontmatter
    frontmatter_recogniser.seen.clear()
    store = facade(tmp_path, cfg)
    store.raw.put("sessions/a.md", note.encode())
    assert {"type": "note", "flag": "secret"} in frontmatter_recogniser.seen
    out = store.raw.read("sessions/a.md").decode()
    assert "[sensitive:marked" in out  # the recogniser saw the frontmatter, so it fired


def test_an_unrouted_class_is_refused_up_front_even_with_no_match(
    tmp_path: Path, owner: Any
) -> None:
    cfg = {
        "storage": {"history": "none"},
        "sensitivity": {"routing": {"enabled": True}},
    }
    with pytest.raises(sensitivity_routing.SensitivityRoutingError):
        sensitivity_routing.route_sensitive_values(
            raw_ref="r",
            text="nothing here\n",
            frontmatter=None,
            config=cfg,
            knowledge_root=tmp_path,
        )
    store = facade(tmp_path, cfg)
    with pytest.raises(sensitivity_routing.SensitivityRoutingError):
        store.raw.put("sessions/a.md", b"nothing private here\n")
    assert store.raw.stat("sessions/a.md") is None


# -- 6. the equality test covers the out-of-corpus mapping branches ---------------------------

OFF_ADAPTER = {
    "backend": "memory",
    "surface_root": "archive",
    "corpus_policy": {"embedded": False, "recallable": False, "merge_eligible": False},
}


@pytest.mark.parametrize(
    "cfg",
    [
        {"storage": {"adapters": {"archive": OFF_ADAPTER}, "mapping": {"old": "archive"}}},
        {
            "storage": {
                "adapters": {"archive": OFF_ADAPTER},
                "mapping": {"old": "archive", "contact": "archive"},
                "routes": [{"page_type": "person", "to": []}],
            }
        },
        {
            "storage": {
                "adapters": {"archive": {**OFF_ADAPTER, "corpus_policy": {"embedded": True}}},
                "mapping": {"old": "archive"},
            }
        },
        {"storage": {"mapping": {"old": "no-such-adapter"}}},
        {"storage": {"adapters": {"archive": OFF_ADAPTER}, "mapping": "nope"}},
        {
            "storage": {"adapters": {"archive": OFF_ADAPTER}, "mapping": {"old": "archive"}},
            "librarian": {"non_intake_sources": ["tool-state", "sync"]},
        },
        {"librarian": {"non_intake_sources": ["tool-state"]}},
    ],
)
def test_the_screen_and_legacy_agree_on_the_out_of_corpus_mapping_branches(cfg: Any) -> None:
    assert screen_mod.whole_page_types(cfg) == raw_screening.whole_page_types(cfg)
    assert screen_mod.out_of_scope_sources(cfg) == raw_screening._out_of_scope_sources(cfg)
    assert screen_mod.rules_configured(cfg) == raw_screening.rules_configured(cfg)
    assert screen_mod.hold_active(cfg) == raw_screening.hold_active(cfg)
    whole = screen_mod.whole_page_types(cfg)
    for meta in ({"type": "old"}, {"type": "person"}, {"type": "note"}, {}):
        assert screen_mod.needs_processing(meta, whole) == raw_screening._needs_processing(
            meta, whole
        )


def test_the_mapping_branches_are_exercised() -> None:
    """Guard the guard: the out-of-corpus branch really adds a page type."""
    cfg = {"storage": {"adapters": {"archive": OFF_ADAPTER}, "mapping": {"old": "archive"}}}
    assert screen_mod.whole_page_types(cfg) == frozenset({"old"})
    assert raw_screening.whole_page_types(cfg) == frozenset({"old"})


@pytest.mark.parametrize(
    "record",
    [
        {"ts": "t", "stage": {PRIVATE: 1}},  # nested key, undeclared field
        {PRIVATE: "v", "ts": "t"},  # top-level key
        {"ts": "t", "excerpt": {PRIVATE: "v"}},  # nested key, declared field
        {"ts": "t", "excerpt": [{"a": {PRIVATE: 1}}]},  # deeper, inside a list
    ],
)
@pytest.mark.parametrize("ledger", ["_drops.jsonl", "_page_recompiles.jsonl"])  # the 2nd is ``*``
def test_a_private_value_in_a_ledger_key_is_refused(
    tmp_path: Path, owner: Any, ledger: str, record: dict[str, Any]
) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    with pytest.raises(ScreeningError) as err:
        store.ledgers.append(ledger, json.dumps(record).encode() + b"\n")
    assert PRIVATE not in str(err.value)
    assert store.ledgers.stat(ledger) is None


def test_a_racing_raw_append_conflicts_and_the_racers_bytes_stay(
    tmp_path: Path, owner: Any
) -> None:
    from athenaeum.storage.backend import ConflictError

    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    store.raw.append("sessions/log.md", b"- first\n")
    backend = store._locations["wiki-markdown-embedded"].backend
    real_read = backend.read

    def racing_read(key: Any, *args: Any, **kwargs: Any) -> bytes:
        data = real_read(key, *args, **kwargs)
        backend.read = real_read  # type: ignore[method-assign]
        store.raw.append("sessions/log.md", b"- racer\n")  # lands between read and put
        return data

    backend.read = racing_read  # type: ignore[method-assign]
    with pytest.raises(ConflictError):
        store.raw.append("sessions/log.md", b"- loser\n")
    assert store.raw.read("sessions/log.md") == b"- first\n- racer\n"
