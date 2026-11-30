# SPDX-License-Identifier: Apache-2.0
"""The artifact registry is complete and agrees with the layout and the local catalog.

Storage epic athenaeum#3221, issue athenaeum#3240. ``athenaeum.storage.registry`` names
every store artifact and every machine-local kind. Three things must stay in step, and
this file is what keeps them there:

* the registry and the source: every file or directory name constant in
  ``src/athenaeum`` is in a row, or in :data:`OUT_OF_SCOPE` with a reason;
* the registry and ``storage.backends.files``: a store row's namespace is the one the
  files layout assigns its path;
* the registry and ``storage.local``: a local row's kind is registered, with the row's
  path and private flag, and every registered kind has a row.

It also carries, unchanged, every assertion of the R3 enumeration test that used to
live in ``tests/test_artifact_registry.py`` (athenaeum#980, slice S5).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from athenaeum import store
from athenaeum.storage import local, registry
from athenaeum.storage.backends.files import (
    KNOWLEDGE_ROOT_LAYOUT,
    SURFACE_LAYOUT,
    FilesBackend,
)
from athenaeum.storage.registry import (
    ARTIFACT_REGISTRY,
    OPERATIONAL_SCOPES,
    PERSISTENCE_CLASSES,
    ArtifactDeclaration,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "athenaeum"

#: Rows whose home is the store but whose file stays where it is until athenaeum#3227.
MOVES_WITH_3227 = {
    "raise-ledger",
    "raise-acceptance-ledger",
    "decay-sweep-records-ledger",
    "drop-ledger",
    "drop-quarantine",
}


def _row(name: str) -> ArtifactDeclaration:
    for entry in ARTIFACT_REGISTRY:
        if entry.name == name:
            return entry
    raise AssertionError(f"no ARTIFACT_REGISTRY entry named {name!r}")


# ---------------------------------------------------------------------------
# Shape and compatibility
# ---------------------------------------------------------------------------


def test_store_registry_is_the_storage_registry_unchanged() -> None:
    assert store.ARTIFACT_REGISTRY is registry.ARTIFACT_REGISTRY
    assert store.ArtifactDeclaration is registry.ArtifactDeclaration
    assert store.PERSISTENCE_CLASSES is registry.PERSISTENCE_CLASSES
    assert store.OPERATIONAL_SCOPES is registry.OPERATIONAL_SCOPES


def test_names_are_unique() -> None:
    names = [entry.name for entry in ARTIFACT_REGISTRY]
    assert len(names) == len(set(names)), "duplicate artifact name in ARTIFACT_REGISTRY"


def test_every_row_has_a_face_and_each_face_is_populated() -> None:
    faces = {e.face for e in ARTIFACT_REGISTRY}
    assert faces == {"store", "local"}
    assert all(e.face in registry.FACES for e in ARTIFACT_REGISTRY)


@pytest.mark.parametrize(
    "bad",
    [
        {"face": "elsewhere"},
        {"anchor": "nowhere"},
        {"namespace": None},
        {"namespace": "not-a-namespace"},
        {"kind": "audit_log"},
        {"kind_pending": "x"},
        {"target_anchor": "cache"},
        {"shape": "blob"},
    ],
)
def test_a_malformed_store_row_is_refused(bad: dict) -> None:
    fields = dict(
        name="bad",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="test",
        face="store",
        namespace="ledgers",
        path="wiki/_x.jsonl",
    )
    fields.update(bad)
    with pytest.raises(ValueError):
        ArtifactDeclaration(**fields)


@pytest.mark.parametrize(
    "bad",
    [
        {"namespace": "ledgers"},
        {"kind": None, "kind_pending": ""},
        {"kind": "audit_log", "kind_pending": "also pending"},
        {"target_anchor": "knowledge-root", "target_path": "wiki/_x.jsonl"},
    ],
)
def test_a_malformed_local_row_is_refused(bad: dict) -> None:
    fields = dict(
        name="bad",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="test",
        face="local",
        kind="audit_log",
        anchor="cache",
        path="remote-audit.jsonl",
    )
    fields.update(bad)
    with pytest.raises(ValueError):
        ArtifactDeclaration(**fields)


def test_target_defaults_to_the_current_location() -> None:
    entry = _row("quarantine-ledger")
    assert entry.target == (entry.anchor, entry.path)
    moved = _row("raise-ledger")
    assert moved.target == ("knowledge-root", "wiki/_raise_ledger.jsonl")
    assert moved.target != (moved.anchor, moved.path)


# ---------------------------------------------------------------------------
# The R3 enumeration, ported from tests/test_artifact_registry.py (athenaeum#980)
# ---------------------------------------------------------------------------


class TestArtifactRegistryEnumeration:
    def test_registry_is_non_empty(self) -> None:
        assert len(ARTIFACT_REGISTRY) > 0

    def test_every_entry_is_an_artifact_declaration(self) -> None:
        for entry in ARTIFACT_REGISTRY:
            assert isinstance(entry, ArtifactDeclaration)

    def test_every_artifact_declares_exactly_one_class(self) -> None:
        for entry in ARTIFACT_REGISTRY:
            assert entry.persistence_class in PERSISTENCE_CLASSES, (
                f"{entry.name!r} declares {entry.persistence_class!r}, "
                f"not one of {sorted(PERSISTENCE_CLASSES)}"
            )

    def test_every_operational_artifact_declares_exactly_one_scope(self) -> None:
        for entry in ARTIFACT_REGISTRY:
            if entry.persistence_class == "operational":
                assert entry.operational_scope in OPERATIONAL_SCOPES, (
                    f"{entry.name!r} is 'operational' but declares scope "
                    f"{entry.operational_scope!r}"
                )
            else:
                assert entry.operational_scope is None, (
                    f"{entry.name!r} is {entry.persistence_class!r} but "
                    f"declares a scope ({entry.operational_scope!r}); only "
                    "'operational' artifacts may"
                )

    def test_post_init_rejects_operational_without_scope(self) -> None:
        with pytest.raises(ValueError, match="operational_scope"):
            ArtifactDeclaration(
                name="bad",
                persistence_class="operational",
                operational_scope=None,
                location="wiki root",
                source_ref="test",
                namespace="ledgers",
            )

    def test_post_init_rejects_scope_on_non_operational(self) -> None:
        with pytest.raises(ValueError, match="must not declare"):
            ArtifactDeclaration(
                name="bad",
                persistence_class="source",
                operational_scope="store-durable",
                location="wiki root",
                source_ref="test",
                namespace="pages",
            )

    def test_post_init_rejects_unknown_class(self) -> None:
        with pytest.raises(ValueError, match="persistence_class"):
            ArtifactDeclaration(
                name="bad",
                persistence_class="not-a-real-class",
                operational_scope=None,
                location="wiki root",
                source_ref="test",
                namespace="pages",
            )


class TestArtifactRegistryClassMembership:
    """Spot-checks tying specific, issue-named artifacts to their R3 class."""

    def test_raw_intake_and_wiki_pages_are_source(self) -> None:
        assert _row("raw-intake").persistence_class == "source"
        assert _row("compiled-wiki-pages").persistence_class == "source"

    def test_search_index_artifacts_are_derived(self) -> None:
        for name in (
            "fts5-index-db",
            "vector-collection",
            "fts5-manifest",
            "vector-manifest",
            "vector-generation-stamp",
            "ingest-manifest",
            "auto-memory-manifest",
        ):
            assert _row(name).persistence_class == "derived"

    def test_quarantine_and_named_wiki_root_ledgers_are_operational_store_durable(self) -> None:
        for name in (
            "quarantine-ledger",
            "merge-provenance-ledger",
            "pending-retractions-ledger",
            "calibration-ledger",
            "reasoning-tier-decisions-ledger",
            "axiom-governance-ledger",
            "corrections-applied-ledger",
            "shape-rules-applied-ledger",
            "shape-rule-dispositions-ledger",
        ):
            entry = _row(name)
            assert entry.persistence_class == "operational"
            assert entry.operational_scope == "store-durable"

    def test_machine_scoped_cache_state_is_operational_machine_local(self) -> None:
        """Design note §5.2 table row 9: detection/zero-yield/killswitch state is
        machine-scoped and must stay OUT of the seam."""
        for name in ("zero-yield-state", "killswitch-state"):
            entry = _row(name)
            assert entry.persistence_class == "operational"
            assert entry.operational_scope == "machine-local"
            assert entry.location == "cache dir"

    def test_ac5_config_class_covers_exactly_the_named_four(self) -> None:
        """AC5: the config class covers rules/, templates/, the authority manifest and
        athenaeum.yaml. The ``_store/`` rows (athenaeum#2772) and the files athenaeum#3240
        found under ``wiki/_schema/`` and ``wiki/_pii-allowlist.yml`` are additions, listed
        here so a new config row is a visible decision."""
        config_entries = {e.name for e in ARTIFACT_REGISTRY if e.persistence_class == "config"}
        assert config_entries - {
            "store-access-declaration",
            "store-review-criteria",
            "pii-allowlist",
            "field-constraints",
            "relevance-policy",
        } == {
            "shape-rules",
            "entity-templates",
            "authority-manifest",
            "athenaeum-config",
        }

    def test_cache_dir_durable_ledgers_are_operational_store_durable(self) -> None:
        """The §5.2 table's cache-dir 'no' (not reconstructible) rows, all eight, are
        declared 'operational'/'store-durable' and still sit in the cache dir."""
        eight = (
            "spend-ledger",
            "push-records-ledger",
            "push-references-ledger",
            "raise-acceptance-ledger",
            "raise-ledger",
            "drop-ledger",
            "drop-quarantine",
            "decay-sweep-records-ledger",
        )
        for name in eight:
            entry = _row(name)
            assert entry.persistence_class == "operational"
            assert entry.operational_scope == "store-durable"
            assert entry.location == "cache dir"
            assert entry.anchor == "cache"

    def test_registry_json_and_compiled_exempt_are_operational_not_config(self) -> None:
        for name in ("corrections-entity-registry", "compiled-exempt-manifest"):
            entry = _row(name)
            assert entry.persistence_class == "operational"
            assert entry.operational_scope == "store-durable"

    def test_preserved_log_area_is_source_not_config(self) -> None:
        assert _row("preserved-log-area").persistence_class == "source"


# ---------------------------------------------------------------------------
# The registry against the files layout (store face)
# ---------------------------------------------------------------------------

#: A file name each namespace accepts, to probe a directory row with.
_LEAF = {
    "pages": "x.md",
    "queue": "x.md",
    "ledgers": "x.jsonl",
    "state": "x.json",
    "config": "x.yaml",
    "quarantine": "x.md",
    "raw": "x.md",
}


def _probe(path: str, shape: str, namespace: str) -> str:
    return f"{path}/{_LEAF[namespace]}" if shape == "dir" else path


def _layout_namespace(rel: str, tmp_path: Path) -> str | None:
    key = FilesBackend(tmp_path / "kb", KNOWLEDGE_ROOT_LAYOUT).key_for(rel)
    return None if key is None else key.namespace


def _store_rows() -> list[ArtifactDeclaration]:
    return [e for e in ARTIFACT_REGISTRY if e.face == "store"]


@pytest.mark.parametrize("entry", _store_rows(), ids=lambda e: e.name)
def test_a_store_rows_namespace_is_what_the_files_layout_assigns_its_path(
    entry: ArtifactDeclaration, tmp_path: Path
) -> None:
    anchor, path = entry.target
    assert entry.namespace is not None
    if anchor == "knowledge-root":
        owner = _layout_namespace(_probe(path, entry.shape, entry.namespace), tmp_path)
        assert owner == entry.namespace, (
            f"{entry.name}: the registry says {entry.namespace!r}, "
            f"the files layout assigns {path!r} to {owner!r}"
        )
    elif anchor in ("excluded-surface", "off-corpus-surface"):
        # A surface is a location of its own with ``SURFACE_LAYOUT``: one ``pages`` namespace.
        assert entry.namespace in SURFACE_LAYOUT
    else:
        # Operator-named directories have no layout of their own.
        assert anchor == "operator-named"


def test_a_row_that_waits_for_3227_is_judged_by_where_it_is_going(tmp_path: Path) -> None:
    for name in MOVES_WITH_3227:
        entry = _row(name)
        anchor, path = entry.target
        assert anchor == "knowledge-root"
        assert entry.namespace is not None
        owner = _layout_namespace(_probe(path, entry.shape, entry.namespace), tmp_path)
        assert owner == entry.namespace, name


def test_current_and_target_locations_differ_only_for_the_rows_that_wait_for_3227() -> None:
    differing = {e.name for e in ARTIFACT_REGISTRY if e.target != (e.anchor, e.path)}
    assert differing == MOVES_WITH_3227
    for name in MOVES_WITH_3227:
        entry = _row(name)
        assert entry.face == "store"
        assert entry.anchor == "cache"
        assert entry.target_anchor == "knowledge-root"


def test_hand_edited_rows_are_in_a_hand_edited_namespace() -> None:
    from athenaeum.storage.backends.files import DEFAULT_HAND_EDITED

    for entry in _store_rows():
        if entry.hand_edited:
            assert entry.namespace in DEFAULT_HAND_EDITED, entry.name


def test_surface_rows_are_private_and_knowledge_root_rows_are_not() -> None:
    for entry in _store_rows():
        if entry.anchor == "excluded-surface":
            assert entry.private, entry.name
        elif entry.anchor == "knowledge-root":
            assert not entry.private, entry.name


# ---------------------------------------------------------------------------
# The registry against the local catalog (local face)
# ---------------------------------------------------------------------------


def _local_kind_rows() -> list[ArtifactDeclaration]:
    """Rows that name a local-face kind: their own, or the interim one of a store row."""
    return [e for e in ARTIFACT_REGISTRY if e.kind is not None or e.interim_kind is not None]


def _row_kind(entry: ArtifactDeclaration) -> str:
    name = entry.kind or entry.interim_kind
    assert name is not None
    return name


@pytest.mark.parametrize("entry", _local_kind_rows(), ids=lambda e: e.name)
def test_a_rows_kind_is_registered_with_the_rows_path_and_private_flag(
    entry: ArtifactDeclaration,
) -> None:
    kind = local.kind(_row_kind(entry))
    if kind.anchor == "root":
        expected_anchor = "knowledge-root"
    elif kind.anchor in local.HOST_ANCHORS:
        expected_anchor = "home"  # the registry's one anchor for everything under the home dir
    else:
        expected_anchor = "cache"
    assert entry.anchor == expected_anchor
    inside = entry.path.startswith(kind.relpath + "/")
    # A keyed kind is one file of a directory the row names (pii_hazard_shadow/<month>.jsonl).
    holds_keyed = kind.keyed and kind.relpath.startswith(entry.path + "/")
    assert entry.path == kind.relpath or inside or holds_keyed, entry.name
    if entry.path == kind.relpath:
        assert entry.shape == kind.shape, entry.name
    assert entry.private == kind.private, entry.name


def test_an_interim_kind_belongs_to_a_row_that_waits_for_3227() -> None:
    assert {e.name for e in ARTIFACT_REGISTRY if e.interim_kind} == MOVES_WITH_3227
    for e in ARTIFACT_REGISTRY:
        if e.interim_kind:
            assert e.face == "store" and e.kind is None and not e.kind_pending, e.name
            assert local.kind(e.interim_kind).anchor == "cache", e.name


@pytest.mark.parametrize(
    "bad",
    [
        {"face": "local", "interim_kind": "audit_log", "kind": "audit_log"},
        {"anchor": "knowledge-root", "interim_kind": "raise_ledger"},
        {"interim_kind": "config"},
        {"interim_kind": "raise_ledger", "target_anchor": "", "target_path": ""},
    ],
)
def test_an_interim_kind_is_refused_off_a_waiting_store_row(bad: dict) -> None:
    base = {
        "name": "x",
        "persistence_class": "operational",
        "operational_scope": "store-durable",
        "location": "cache dir",
        "source_ref": "t",
        "face": "store",
        "namespace": "ledgers",
        "anchor": "cache",
        "path": "x.jsonl",
        "target_anchor": "knowledge-root",
        "target_path": "wiki/x.jsonl",
    }
    with pytest.raises(ValueError):
        ArtifactDeclaration(**{**base, **bad})
    assert ArtifactDeclaration(**{**base, "interim_kind": "raise_ledger"}).interim_kind


def test_every_registered_kind_has_a_row() -> None:
    covered = {_row_kind(e) for e in _local_kind_rows()}
    missing = sorted(set(local.kinds()) - covered)
    assert not missing, f"registered kinds with no registry row: {missing}"


def test_a_local_row_without_a_kind_is_not_secretly_one() -> None:
    relpaths = {k.relpath for k in local.kinds().values() if k.anchor == "cache"}
    for entry in ARTIFACT_REGISTRY:
        if entry.face == "local" and entry.kind is None:
            assert entry.kind_pending, entry.name
            assert entry.path not in relpaths, f"{entry.name} is a kind now; name it"


def test_only_the_config_kind_resolves_inside_a_store_location() -> None:
    # The one other root kind is the operator's quiesce sentinel; the set is pinned.
    assert {k.name for k in local.kinds().values() if k.anchor == "root"} == {
        "config",
        "quiesce_marker",
    }
    assert local._STORE_RESIDENT == {"config", "quiesce_marker"}
    assert {e.name for e in ARTIFACT_REGISTRY if e.face == "store" and e.kind} == {
        "athenaeum-config"
    }
    config_row = _row("athenaeum-config")
    assert (config_row.kind, config_row.namespace, config_row.path) == (
        "config",
        "config",
        "athenaeum.yaml",
    )


def test_every_other_registered_kind_is_refused_inside_a_store_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the cache root (and the home directory) declared a store, only a store-resident
    kind (``config``, ``quiesce_marker``) resolves."""
    cache = tmp_path / "cache"
    home = tmp_path / "home"
    for kind in local.kinds().values():
        if kind.override_env:  # an operator override would move the kind out of the cache
            monkeypatch.delenv(kind.override_env, raising=False)
    accessors = {
        "state": local.state,
        "ledger": local.ledger,
        "log": local.log,
        "secret": local.secret,
        "sqlite": local.sqlite,
        "area": local.area,
        "handoff": local.handoff,
        "lock": local.lock,
        "text": local.text,
    }
    local._reset_store_locations()
    local.register_store_location(cache)
    local.register_store_location(home)
    try:
        for name, kind in local.kinds().items():
            if name in local._STORE_RESIDENT:
                continue
            api = sorted(kind.apis)[0]
            with pytest.raises(local.LocalRefusal, match="store location"):
                if api.startswith("host_file"):
                    local.host_file(name, home=home)
                elif api.startswith("host_dir"):
                    local.host_dir(name, home=home)
                elif kind.keyed:
                    accessors[api](name, cache_dir=cache, key="k")
                else:
                    accessors[api](name, cache_dir=cache)
        root = tmp_path / "kb"
        local.register_store_location(root)
        local.write_config(root, "a: 1\n")
        assert local.read_config(root) == "a: 1\n"
        local.text("quiesce_marker", root=root).write("x\n")
        assert local.text("quiesce_marker", root=root).read() == "x\n"
    finally:
        local._reset_store_locations()


#: The kinds athenaeum#3518 registered, with the file each one's writer names. Every one has
#: a registry row (its own, or the interim one of a store row that waits for athenaeum#3227), and no
#: row for such a file is still ``kind_pending``.
_TABLE_FILES = {
    "kill_switch": "disabled",
    "stopwords_cache": "stopwords.txt",
    "topics_trace": "_last_turn_topics.jsonl",
    "context_seen": "context-seen-{key}.txt",
    "adapter_provenance": "_adapter_provenance_records.jsonl",
    "decay_sweep_records": "_decay_sweep_records.jsonl",
    "redaction_ledger": "_redaction_ledger.jsonl",
    "drop_ledger": "_drops.jsonl",
    "store_intake_dispatch": "_store_intake_dispatch.jsonl",
    "raise_ledger": "_raise_ledger.jsonl",
    "raise_acceptance_ledger": "_raise_acceptance.jsonl",
    "pii_hazard_shadow": "pii_hazard_shadow/{key}.jsonl",
    "subject_population_reports": "1944/subject-population-{key}.jsonl",
    "hook_notice_shown": "hook_notice_shown",
    "live_session_markers": "live-session-markers",
    "storage_moves": "storage_moves",
    "drop_quarantine": "drop-quarantine",
    "wiki_vectors_generation": "wiki-vectors/.generation",
    "quiesce_marker": ".athenaeum-quiesce",
    "schedule_launchd_plist": "Library/LaunchAgents/com.athenaeum.run.plist",
    "schedule_launchd_log": "Library/Logs/athenaeum-run.log",
    "schedule_systemd_service": ".config/systemd/user/athenaeum-run.service",
    "schedule_systemd_timer": ".config/systemd/user/athenaeum-run.timer",
    "schedule_systemd_stamp": "systemd/timers/stamp-athenaeum-run.timer",
    "schedule_state_dir": ".local/state/athenaeum",
    "schedule_run_log": ".local/state/athenaeum/schedule-run.log",
    "schedule_no_prior_crontab": ".local/state/athenaeum/schedule-no-prior-crontab",
    "notify_config": "athenaeum/notify.yaml",
    "claude_projects": "projects",
    "claude_settings": "",
}


@pytest.mark.parametrize("name", sorted(_TABLE_FILES))
def test_every_table_kind_has_a_row_at_the_path_its_writer_uses(name: str) -> None:
    assert local.kind(name).relpath == _TABLE_FILES[name]
    rows = [e for e in _local_kind_rows() if _row_kind(e) == name]
    assert len(rows) == 1, f"{name}: expected one registry row, found {[r.name for r in rows]}"
    assert not rows[0].kind_pending


def test_no_row_for_a_file_named_in_the_table_is_still_kind_pending() -> None:
    named = set(_TABLE_FILES.values())
    for entry in ARTIFACT_REGISTRY:
        if entry.kind_pending:
            assert entry.path not in named, f"{entry.name} is a kind now; name it"
    # what is still pending is exactly the files no kind has been registered for
    assert {e.name for e in ARTIFACT_REGISTRY if e.kind_pending} == {
        "off-corpus-fts5-index-db",
        "off-corpus-vector-collection",
        "run-lockfile",
        "body-email-index",
        "contact-attribution-calibration",
        "remote-instructions-template",
        "remote-recall-lead-template",
        "recall-overflow-template",
        "recall-access-withheld-template",
        "recall-unmatched-names-template",
    }


# ---------------------------------------------------------------------------
# Completeness: every file or directory name constant in the source
# ---------------------------------------------------------------------------

_CONSTANT = re.compile(r"(_FILENAME|_DIRNAME|_DIR_NAME|_RELPATH|_NAME|_MANIFEST)$")
_FILE_SUFFIXES = (
    ".json",
    ".jsonl",
    ".md",
    ".yaml",
    ".yml",
    ".db",
    ".sqlite",
    ".log",
    ".lock",
    ".sock",
    ".txt",
    ".tsr",
    ".ots",
)

#: Names a constant gives that are not athenaeum artifacts, and why.
OUT_OF_SCOPE: dict[str, str] = {
    "MEMORY.md": "Claude Code's own auto-memory index, read and linted by athenaeum; "
    "the file belongs to Claude Code, not to athenaeum's store or cache",
}


def _names_a_file_or_directory(constant: str, value: str) -> bool:
    if not value or " " in value or any(ch in value for ch in "*{}<>"):
        return False
    if constant.lstrip("_").endswith(("FILENAME", "DIRNAME", "DIR_NAME", "RELPATH")):
        return True
    return value.endswith(_FILE_SUFFIXES) or value.startswith(("_", "."))


def _scan_constants() -> dict[str, set[str]]:
    """Every ``*_FILENAME`` / ``*_DIRNAME`` / ``*_RELPATH`` / ``*_NAME`` string constant that
    names a file or directory (and the ``*_MANIFEST`` ones), as ``{value: {module:CONSTANT}}``."""
    found: dict[str, set[str]] = {}
    for path in sorted(SRC.rglob("*.py")):
        module = path.relative_to(SRC).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            else:
                continue
            if not (
                isinstance(target, ast.Name)
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and _CONSTANT.search(target.id)
                and _names_a_file_or_directory(target.id, value.value)
            ):
                continue
            found.setdefault(value.value, set()).add(f"{module}:{target.id}")
    return found


def _registered_names() -> set[str]:
    return {name for entry in ARTIFACT_REGISTRY for name in entry.names}


def test_the_scan_finds_the_constants_the_issue_names() -> None:
    found = _scan_constants()
    for expected in (
        "_corrections_parked.json",
        "_transcript_receipts",
        "_retired_names.yaml",
        "_subject_registry.json",
        "_deferred_work.md",
        "full-compile-stamp.json",
        "_seals",
        "_witness_anchors",
        "_type_rejected",
        "_store_decisions",
        "_verdicts_history.jsonl",
    ):
        assert expected in found, expected
    assert len(found) >= 120


def test_every_file_and_directory_name_constant_is_registered_or_out_of_scope() -> None:
    registered = _registered_names()
    unaccounted = {
        value: sorted(where)
        for value, where in _scan_constants().items()
        if value not in registered and value not in OUT_OF_SCOPE
    }
    assert not unaccounted, (
        "a file or directory name constant has no row in athenaeum.storage.registry: add "
        f"one, or add the name to OUT_OF_SCOPE with the reason: {unaccounted}"
    )


def test_out_of_scope_names_are_not_registered_and_are_still_in_the_source() -> None:
    registered = _registered_names()
    found = _scan_constants()
    for name, reason in OUT_OF_SCOPE.items():
        assert reason.strip(), name
        assert name not in registered, f"{name} has a row now; drop it from OUT_OF_SCOPE"
        assert name in found, f"{name} is no longer in the source; drop it from OUT_OF_SCOPE"
