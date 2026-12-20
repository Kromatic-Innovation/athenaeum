# SPDX-License-Identifier: Apache-2.0
"""The files backend writes where today's code writes (athenaeum#3234).

Each namespace's directory is pinned against what the current code does: the
real resolvers (``surface_root_for_class``, ``resolve_store_for_class``,
``EXCLUDED``), the real writers (``quarantine_file``, ``write_stuck_ledger``,
``write_pending_merge``) and the real readers (``load_config``). Nothing here
may move a file: the layout changes only with athenaeum#3227.
"""

from __future__ import annotations

import json
import re
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum.config import resolve_quarantine_max_attempts
from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
from athenaeum.quarantine import (
    QUARANTINE_DIR_NAME,
    QUARANTINE_LEDGER_FILENAME,
    quarantine_file,
    read_quarantine_ledger,
)
from athenaeum.storage import as_store
from athenaeum.storage.backend import BackendKeyError, Key
from athenaeum.storage.backends import files as files_mod
from athenaeum.storage.backends.files import (
    KNOWLEDGE_ROOT_LAYOUT,
    SURFACE_LAYOUT,
    FilesBackend,
)
from athenaeum.storage.filestore import StoreKey
from athenaeum.storage.loading import load_config
from athenaeum.storage.routing import (
    DEFAULT_ADAPTER_NAME,
    EXCLUDED,
    STORE_RAW_DIRNAME,
    WIKI_MARKDOWN_EMBEDDED,
    resolve_store_for_class,
    surface_root_for_class,
)
from athenaeum.stuck_ledger import STUCK_MANIFEST_NAME, write_stuck_ledger


def _kstore(directory: Path) -> Any:
    """The store over the knowledge root that holds *directory* (``wiki`` or ``raw``)
    (athenaeum#3919)."""
    from athenaeum.storage import as_store

    return as_store(directory.parent)



@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "knowledge"


@pytest.fixture
def backend(root: Path) -> FilesBackend:
    return FilesBackend(root, KNOWLEDGE_ROOT_LAYOUT)


def _tree(root: Path) -> set[str]:
    return {
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and not p.name.endswith(".tmp")
    }


# -- the whole map, pinned --------------------------------------------------------


def test_one_object_per_namespace_lands_at_todays_path(backend: FilesBackend, root: Path) -> None:
    writes = {
        Key("pages", "people/ada.md"): "wiki/people/ada.md",
        Key("queue", "_pending_merges.md"): "wiki/_pending_merges.md",
        Key("queue", "_pending_questions.md"): "wiki/_pending_questions.md",
        Key("ledgers", "_quarantine.jsonl"): "wiki/_quarantine.jsonl",
        Key("state", "_stuck_files.json"): "wiki/_stuck_files.json",
        Key("quarantine", "src/f.md"): "wiki/_quarantine/src/f.md",
        Key("raw", "auto-memory/scope/f.md"): "raw/auto-memory/scope/f.md",
        Key("raw", f"{STORE_RAW_DIRNAME}/s1/note.md"): "raw/_stores/s1/note.md",
        Key("config", "athenaeum.yaml"): "athenaeum.yaml",
    }
    for key in writes:
        backend.put(key, b"x")
    assert _tree(root) == set(writes.values())


def test_the_directory_names_come_from_the_modules_that_own_them(root: Path) -> None:
    assert KNOWLEDGE_ROOT_LAYOUT["pages"].directory == WIKI_MARKDOWN_EMBEDDED.surface_root
    for namespace in ("queue", "ledgers", "state"):
        assert KNOWLEDGE_ROOT_LAYOUT[namespace].directory == WIKI_MARKDOWN_EMBEDDED.surface_root
    assert KNOWLEDGE_ROOT_LAYOUT["quarantine"].directory == (
        f"{WIKI_MARKDOWN_EMBEDDED.surface_root}/{QUARANTINE_DIR_NAME}"
    )
    assert KNOWLEDGE_ROOT_LAYOUT["raw"].directory == "raw"
    assert KNOWLEDGE_ROOT_LAYOUT["config"].directory == ""
    assert SURFACE_LAYOUT["pages"].directory == ""


# -- pages -------------------------------------------------------------------------


def test_pages_resolve_where_the_real_resolver_and_store_put_them(
    backend: FilesBackend, root: Path
) -> None:
    wiki = surface_root_for_class(None, {}, root)
    assert wiki == root / "wiki"
    store = resolve_store_for_class(None, {}, root)

    backend.put(Key("pages", "people/ada.md"), b"from the backend")
    old_path = store.path_of(StoreKey(DEFAULT_ADAPTER_NAME, "people/ada.md"))
    assert old_path == root / "wiki" / "people" / "ada.md"
    assert old_path.read_bytes() == b"from the backend"
    assert store.read(StoreKey(DEFAULT_ADAPTER_NAME, "people/ada.md")) == b"from the backend"

    store.put(StoreKey(DEFAULT_ADAPTER_NAME, "people/bob.md"), b"from the old store")
    assert backend.read(Key("pages", "people/bob.md")) == b"from the old store"


def test_pages_skip_what_the_wiki_scan_skips(backend: FilesBackend, root: Path) -> None:
    backend.put(Key("pages", "people/ada.md"), b"x")
    backend.put(Key("queue", "_pending_merges.md"), b"x")
    backend.put(Key("quarantine", "src/f.md"), b"x")
    backend.put(Key("ledgers", "_drops.jsonl"), b"x")
    listed = [m.key.name for m in backend.list("pages").items]
    assert listed == ["people/ada.md"]


# -- excluded surface (a location of its own) -------------------------------------------


def test_an_excluded_location_is_its_own_root_and_private(root: Path) -> None:
    excluded_root = EXCLUDED.resolve_root(root)
    assert excluded_root == root / "excluded"
    be = FilesBackend(excluded_root, SURFACE_LAYOUT, sensitive=True)
    be.put(Key("pages", "contacts/ada.md"), b"private")
    path = excluded_root / "contacts" / "ada.md"
    assert path.read_bytes() == b"private"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    from athenaeum.storage.filestore import FilesystemStore

    old = FilesystemStore(root, {"excluded": excluded_root})
    assert old.read(StoreKey("excluded", "contacts/ada.md")) == b"private"


# -- raw, quarantine and ledgers: the real quarantine writer -----------------------------


def test_the_real_quarantine_writer_and_the_backend_agree(
    backend: FilesBackend, root: Path
) -> None:
    wiki, raw_root = root / "wiki", root / "raw"
    backend.put(Key("raw", "src/f.md"), b"raw intake")
    raw_file = SimpleNamespace(path=raw_root / "src" / "f.md", source="src", ref="src/f.md")

    quarantine_file(
        raw_file,
        wiki_store=_kstore(wiki),
        raw_store=_kstore(raw_root),
        bound="bytes",
        detail="d",
        violations=2,
    )

    assert backend.stat(Key("raw", "src/f.md")) is None
    assert backend.read(Key("quarantine", "src/f.md")) == b"raw intake"
    ledger = backend.read(Key("ledgers", QUARANTINE_LEDGER_FILENAME))
    assert json.loads(ledger.splitlines()[0])["quarantine_path"] == "_quarantine/src/f.md"
    assert (wiki / QUARANTINE_LEDGER_FILENAME).read_bytes() == ledger
    # And the real reader sees a ledger the backend appended.
    from athenaeum.storage.backend import append

    append(
        backend,
        Key("ledgers", QUARANTINE_LEDGER_FILENAME),
        b'{"kind":"quarantine","id":"x","ref":"r"}\n',
    )
    assert read_quarantine_ledger(_kstore(wiki))[-1]["id"] == "x"


# -- queue ----------------------------------------------------------------------------------


def test_the_real_pending_merge_writer_writes_a_queue_object(
    backend: FilesBackend, root: Path
) -> None:
    write_pending_merge(
        root / "wiki" / "_pending_merges.md",
        merge_target_name="Ada",
        sources=["a.md", "b.md"],
        rationale="same person",
        draft_merged_body="body",
        confidence=0.9,
    )
    text = backend.read(Key("queue", "_pending_merges.md"))
    assert text.startswith(b"# Pending Merges")
    # and the real parser reads what the backend now rewrites, unchanged
    backend.put(Key("queue", "_pending_merges.md"), text)
    assert len(parse_pending_merges(root / "wiki" / "_pending_merges.md")) == 1


# -- state ------------------------------------------------------------------------------------


def test_the_real_state_writer_and_the_backend_agree(backend: FilesBackend, root: Path) -> None:
    write_stuck_ledger(as_store(root), {"raw/a.md": {"attempts": 1}})
    data = backend.read(Key("state", STUCK_MANIFEST_NAME))
    assert json.loads(data)["files"] == {"raw/a.md": {"attempts": 1}}


# -- config -------------------------------------------------------------------------------------


def test_the_real_config_reader_reads_what_the_backend_wrote(
    backend: FilesBackend, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ATHENAEUM_QUARANTINE_MAX_ATTEMPTS", raising=False)
    backend.put(Key("config", "athenaeum.yaml"), b"librarian:\n  quarantine_max_attempts: 7\n")
    assert resolve_quarantine_max_attempts(load_config(root)) == 7


# -- namespaces that share wiki/ ---------------------------------------------------------------


def test_namespaces_sharing_wiki_do_not_list_each_others_objects(
    backend: FilesBackend,
) -> None:
    objects = {
        "pages": "people/ada.md",
        "queue": "_pending_merges.md",
        "ledgers": "_drops.jsonl",
        "state": "_stuck_files.json",
        "quarantine": "src/f.md",
        "raw": "auto-memory/s/f.md",
        "config": "athenaeum.yaml",
    }
    for namespace, name in objects.items():
        backend.put(Key(namespace, name), b"x")
    for namespace, name in objects.items():
        assert [m.key.name for m in backend.list(namespace).items] == [name], namespace


@pytest.mark.parametrize(
    ("namespace", "name"),
    [
        ("pages", "_drops.jsonl"),
        ("pages", "people/_hidden.md"),
        ("pages", "_quarantine/x.md"),
        ("queue", "a.md"),
        ("queue", "_x.jsonl"),
        ("ledgers", "a.jsonl"),
        ("ledgers", "_x.md"),
        ("state", "a.json"),
        ("state", "_x.jsonl"),
        ("config", "other.yaml"),
        ("config", "wiki/x.md"),
        ("queue", "_quarantine/x.md"),
    ],
)
def test_a_name_that_belongs_to_another_namespace_is_refused(
    backend: FilesBackend, root: Path, namespace: str, name: str
) -> None:
    with pytest.raises(BackendKeyError):
        backend.put(Key(namespace, name), b"x")
    assert not root.exists() or _tree(root) == set()
    with pytest.raises(BackendKeyError):
        backend.read(Key(namespace, name))


def test_an_unknown_namespace_is_refused(backend: FilesBackend) -> None:
    with pytest.raises(BackendKeyError):
        backend.put(Key("nonesuch", "x"), b"x")
    with pytest.raises(BackendKeyError):
        backend.list("nonesuch")


# -- the whole inventory -------------------------------------------------------------------
#
# Every file the current code writes under a knowledge root, from the constants
# that name it, each pinned to one namespace, one key and one path.


def _inventory() -> list[tuple[str, str, str]]:
    """``(namespace, key name, path under the knowledge root)`` for each file."""
    from athenaeum import (
        calibration,
        compiled_exempt,
        corrections,
        decisions,
        drops,
        erasure,
        field_constraints,
        librarian,
        page_recompile_apply,
        pii,
        raise_ledger,
        receipt_sealers,
        relevance_policy,
        store_access,
        store_decisions,
        store_links,
        store_reviews,
        subject_population,
        tiers,
        transcript_receipts,
        verdict_effects,
        verdicts,
        wiki_write_guard,
        witness_anchor,
    )
    from athenaeum import stuck_ledger as stuck

    wiki = "wiki"
    rows: list[tuple[str, str, str]] = []

    def add(namespace: str, name: str, path: str) -> None:
        rows.append((namespace, name, path))

    def under_wiki(namespace: str, name: str) -> None:
        add(namespace, name, f"{wiki}/{name}")

    under_wiki("pages", "people/ada.md")
    under_wiki("pages", "concepts/deep/nest.md")
    for name in (
        "_pending_questions.md",
        "_pending_questions_archive.md",
        "_pending_merges.md",
        "_pending_merges_archive.md",
        librarian.DEFERRED_MANIFEST_NAME,
    ):
        under_wiki("queue", name)
    for name in (
        "_index.md",
        tiers._RETIRED_NAMES_FILENAME,
        stuck.STUCK_MANIFEST_NAME,
        stuck.NEVER_INGEST_HOLDOUT_MANIFEST_NAME,
        verdicts.EPOCH_REGISTRY_FILENAME,
        corrections.PARKED_CORRECTIONS_FILENAME,
        subject_population.SUBJECT_REGISTRY_FILENAME,
        librarian.QUARANTINE_CANDIDATE_MANIFEST_NAME,
        page_recompile_apply.JOURNAL_FILENAME,
        f"{verdict_effects.FOLD_EVIDENCE_DIRNAME}/pair-key.md",
    ):
        under_wiki("state", name)
    ledger_files = [
        QUARANTINE_LEDGER_FILENAME,
        "_merge_provenance.jsonl",
        "_pending_retractions.jsonl",
        calibration.CALIBRATION_LEDGER_FILENAME,
        "_reasoning_tier_decisions.jsonl",
        "_axiom_governance.jsonl",
        "_corrections_applied.jsonl",
        "_note_corrections_applied.jsonl",
        "_shape_rules_applied.jsonl",
        "_shape_rule_dispositions.jsonl",
        "_rule_proposals.jsonl",
        erasure.REDACTION_LEDGER_FILENAME,
        raise_ledger.RAISE_LEDGER_FILENAME,
        drops.DROP_LEDGER_FILENAME,
        decisions.MIGRATED_QUEUE_FILENAME,
        "_page_recompiles.jsonl",
        "_store_link_rejected.jsonl",
        "_verdicts_history.jsonl",
        "_attribution_log.jsonl",
        "_auto_apply_proposals.jsonl",
    ]
    for name in ledger_files:
        under_wiki("ledgers", name)
    seals = receipt_sealers.SEALS_DIRNAME
    receipts = transcript_receipts.RECEIPTS_DIRNAME
    anchors = witness_anchor.WITNESS_ANCHORS_DIRNAME
    for name in (
        f"{verdicts.LEDGER_DIRNAME}/2026-11.jsonl",
        f"{receipts}/2026-11.jsonl",
        f"{receipts}/{seals}/2026-11.jsonl",
        f"{receipts}/{seals}/{receipt_sealers.ANCHORS_DIRNAME}/2026-11.jsonl",
        f"{anchors}/2026-11.jsonl",
        f"{anchors}/{witness_anchor.WITNESS_ANCHOR_PROOFS_DIRNAME}/abc123.ots",
    ):
        under_wiki("ledgers", name)
    add("ledgers", f"{store_reviews.REVIEW_STATE_DIRNAME}/s1.jsonl", "_store_reviews/s1.jsonl")
    add("ledgers", f"{store_decisions.QUEUE_DIRNAME}/s1.jsonl", "_store_decisions/s1.jsonl")
    add("state", "registry.json", "registry.json")
    add("state", compiled_exempt.COMPILED_EXEMPT_FILENAME, compiled_exempt.COMPILED_EXEMPT_FILENAME)
    for name in (
        "athenaeum.yaml",
        "authority-manifest.yaml",
        "writer-registry.yaml",
        "rules/shape.yaml",
        "templates/_entity-template.md",
    ):
        add("config", name, name)
    for name in (
        "_schema/_entity-template.md",
        "_schema/_entity-template-person.md",
        "_schema/_type-guidance-person.md",
        f"_schema/{field_constraints.FIELD_CONSTRAINTS_FILENAME}",
        f"_schema/{relevance_policy.POLICY_FILENAME}",
        store_access.DECLARATION_RELPATH,
        "_store/reviews/audit.md",
        pii.PII_ALLOWLIST_FILENAME,
    ):
        add("config", f"wiki/{name}", f"{wiki}/{name}")
    add("quarantine", "src/f.md", f"{wiki}/{QUARANTINE_DIR_NAME}/src/f.md")
    for dirname in (
        wiki_write_guard.TYPE_REJECTED_DIR_NAME,
        field_constraints.FIELD_CONSTRAINT_REJECTED_DIR_NAME,
        store_links.STORE_LINK_REJECTED_DIR_NAME,
    ):
        add("quarantine", f"{dirname}/rejected.md", f"{wiki}/{dirname}/rejected.md")
    for name in (
        "auto-memory/scope/f.md",
        f"{STORE_RAW_DIRNAME}/s1/note.md",
        "_resolved_contradictions.jsonl",
        "_librarian-clusters-1.jsonl",
        "plain.md",
    ):
        add("raw", name, f"raw/{name}")
    return rows


def test_every_inventoried_file_has_exactly_one_namespace_key_and_path(
    backend: FilesBackend, root: Path
) -> None:
    rows = _inventory()
    assert len({r[2] for r in rows}) == len(rows), "inventory lists a path twice"
    for _, _, rel in rows:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rel.encode())

    expected: dict[str, dict[str, str]] = {}
    for namespace, name, rel in rows:
        expected.setdefault(namespace, {})[name] = rel
    listed_total = 0
    for namespace in KNOWLEDGE_ROOT_LAYOUT:
        listed = {m.key.name for m in backend.list(namespace, limit=10_000).items}
        listed_total += len(listed)
        assert listed == set(expected.get(namespace, {})), namespace
        for name, rel in expected.get(namespace, {}).items():
            assert backend.read(Key(namespace, name)) == rel.encode(), (namespace, name)

    # Every file on disk is listed by exactly one namespace.
    on_disk = [p for p in root.rglob("*") if p.is_file()]
    assert listed_total == len(on_disk) == len(rows)


def test_a_put_through_each_inventoried_key_lands_at_the_inventoried_path(
    backend: FilesBackend, root: Path
) -> None:
    for namespace, name, rel in _inventory():
        backend.put(Key(namespace, name), b"x")
        assert (root / rel).read_bytes() == b"x", (namespace, name)
    assert backend.stat(Key("pages", "people/ada.md")) is not None


def test_emulated_append_works_in_every_namespace(root: Path) -> None:
    from athenaeum.storage.backend import append, read_appended
    from athenaeum.storage.conformance import RequiredOnly

    emulated = RequiredOnly(FilesBackend(root, KNOWLEDGE_ROOT_LAYOUT))
    for namespace, name, _ in _inventory():
        append(emulated, Key(namespace, name), b"a\n")
        append(emulated, Key(namespace, name), b"b\n")
        assert read_appended(emulated, Key(namespace, name)) == b"a\nb\n", (namespace, name)
        names = [m.key.name for m in emulated.list(namespace, limit=10_000).items]
        assert name + "/000000000001" in names


def test_every_underscore_file_name_in_the_source_is_addressable() -> None:
    """A name literal under ``src`` that looks like a wiki sidecar classifies."""
    import ast

    from athenaeum.storage.backends.files import wiki_class

    src = Path(__file__).resolve().parents[2] / "src" / "athenaeum"
    pattern = re.compile(r"^_[A-Za-z0-9_.-]+\.(jsonl|json|md|yaml|yml)$")
    unclaimed: set[str] = set()
    for path in src.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if pattern.match(node.value) and wiki_class(node.value) is None:
                    unclaimed.add(node.value)
    assert unclaimed == set()


def test_rejected_pages_keep_the_names_the_primary_quarantine_has(
    backend: FilesBackend, root: Path
) -> None:
    backend.put(Key("quarantine", "src/f.md"), b"moved")
    backend.put(Key("quarantine", "_type_rejected/a.md"), b"rejected")
    assert (root / "wiki/_quarantine/src/f.md").read_bytes() == b"moved"
    assert (root / "wiki/_type_rejected/a.md").read_bytes() == b"rejected"
    assert [m.key.name for m in backend.list("quarantine").items] == [
        "_type_rejected/a.md",
        "src/f.md",
    ]


# -- case variants of reserved names ------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "_Schema/types.md",
        "_SCHEMA/types.md",
        "_Verdicts/v.md",
        "_Verdicts/2026-11.jsonl",
        "_Quarantine/src/f.md",
        "_INDEX.md",
        "_Index.md",
        "_Pending_Merges.md",
        "_Type_Rejected/a.md",
        "_Transcript_Receipts/x.jsonl",
        "_Drops.jsonl",
        "_Stuck_Files.json",
        "_Fold_Evidence/p.md",
        "_Store/access.yaml",
        "_Store_Reviews/s.jsonl",
        "_PII-allowlist.yml",
        "_Retired_Names.yaml",
        "_Attribution/suspects/x.md",
        "_attribution/suspects/x.md",
        "_attribution/_key",
    ],
)
def test_a_case_variant_of_a_reserved_name_is_refused_by_every_namespace(
    backend: FilesBackend, root: Path, name: str
) -> None:
    """On a case-insensitive filesystem these alias reserved files, so none may take them."""
    for namespace in ("pages", "queue", "ledgers", "state", "config"):
        with pytest.raises(BackendKeyError):
            backend.put(Key(namespace, name), b"alias")
        with pytest.raises(BackendKeyError):
            backend.put(Key(namespace, f"wiki/{name}"), b"alias")
    assert not root.exists() or _tree(root) == set()


def test_a_case_variant_cannot_overwrite_a_config_file(backend: FilesBackend, root: Path) -> None:
    backend.put(Key("config", "wiki/_schema/types.md"), b"policy")
    for namespace in ("queue", "state", "ledgers", "pages"):
        with pytest.raises(BackendKeyError):
            backend.put(Key(namespace, "_Schema/types.md"), b"clobber")
    assert (root / "wiki/_schema/types.md").read_bytes() == b"policy"


def test_a_case_variant_of_a_rejected_dir_is_refused_in_quarantine(
    backend: FilesBackend,
) -> None:
    with pytest.raises(BackendKeyError):
        backend.put(Key("quarantine", "_Type_Rejected/a.md"), b"x")


def test_the_ledgers_listing_walks_only_its_own_directories(
    backend: FilesBackend, monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    (root / "raw").mkdir(parents=True)
    (root / "raw" / "x.md").write_text("x")
    (root / "wiki" / "people").mkdir(parents=True)
    backend.put(Key("ledgers", "_store_reviews/s1.jsonl"), b"{}\n")
    scanned: list[str] = []
    real = files_mod._scandir

    def spy(fd: int, display: str):
        scanned.append(display)
        return real(fd, display)

    monkeypatch.setattr(files_mod, "_scandir", spy)
    backend.list("ledgers", "_store_reviews/")
    assert "raw" not in scanned and "wiki/people" not in scanned
    scanned.clear()
    backend.list("ledgers")
    assert "raw" not in scanned
    assert "wiki/people" not in scanned


def test_wiki_attribution_is_unowned() -> None:
    from athenaeum.storage.backends.files import wiki_class

    for name in ("_attribution/_key", "_attribution/suspects/x.md", "_attribution/log.jsonl"):
        assert wiki_class(name) is None
