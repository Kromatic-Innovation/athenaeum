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

from athenaeum.storage import filestore as store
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
#: The raise ledgers (athenaeum#3660), the drop ledger and quarantine (athenaeum#3661) and the
#: decay-sweep, redaction and adapter provenance ledgers (athenaeum#3662) have moved; their old
#: cache files are ``*-legacy`` rows. None is left waiting, so the set is empty and the tests
#: below check that no row still names an interim kind or a different target.
MOVES_WITH_3227: frozenset[str] = frozenset()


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


@pytest.mark.parametrize("bad", [{"private": False}, {}])
def test_a_local_row_holding_personal_data_must_be_private(bad: dict) -> None:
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
        personal_data=True,
    )
    fields.update(bad)
    with pytest.raises(ValueError, match="personal data must be private"):
        ArtifactDeclaration(**fields)
    ArtifactDeclaration(**{**fields, "private": True})


def test_every_pending_personal_data_row_is_private() -> None:
    """The set comes from the ``personal_data`` field, never from a list written here."""
    pending = [e for e in ARTIFACT_REGISTRY if e.face == "local" and e.kind_pending]
    holding = [e for e in pending if e.personal_data]
    assert holding, "no pending row declares personal data: the check below would be vacuous"
    for entry in holding:
        assert entry.private, f"{entry.name} holds personal data and is pending but not private"


def test_the_rows_the_issue_names_as_holding_personal_data_do_so() -> None:
    for name in (
        "topics-trace",
        "pii-hazard-shadow-ledger",
        "off-corpus-fts5-index-db",
        "off-corpus-vector-collection",
        "body-email-index",
    ):
        entry = _row(name)
        assert entry.personal_data and entry.private, name


def test_redaction_and_adapter_provenance_ledgers_are_store_rows_in_the_store() -> None:
    """athenaeum#3662 moved both into the store; each old cache file has a legacy row."""
    for name, path in (
        ("redaction-ledger", "wiki/_redaction_ledger.jsonl"),
        ("adapter-provenance-records", "wiki/_adapter_provenance_records.jsonl"),
        ("decay-sweep-records-ledger", "wiki/_decay_sweep_records.jsonl"),
    ):
        entry = _row(name)
        assert entry.face == "store" and entry.namespace == "ledgers", name
        assert entry.operational_scope == "store-durable", name
        assert (entry.anchor, entry.path) == ("knowledge-root", path), name
        assert entry.target == (entry.anchor, entry.path), name
        assert entry.interim_kind is None, name
        legacy = _row(f"{name}-legacy")
        assert (legacy.face, legacy.anchor) == ("local", "cache"), name
        assert legacy.path == path.removeprefix("wiki/"), name


def test_target_defaults_to_the_current_location() -> None:
    entry = _row("quarantine-ledger")
    assert entry.target == (entry.anchor, entry.path)
    # No registry row waits any more; a declared target still wins over the location.
    waiting = ArtifactDeclaration(
        name="x",
        persistence_class="operational",
        operational_scope="store-durable",
        location="cache dir",
        source_ref="t",
        face="store",
        namespace="ledgers",
        anchor="cache",
        path="x.jsonl",
        target_anchor="knowledge-root",
        target_path="wiki/x.jsonl",
    )
    assert waiting.target == ("knowledge-root", "wiki/x.jsonl")
    assert waiting.target != (waiting.anchor, waiting.path)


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
            "store-settings-record",
        } == {
            "shape-rules",
            "entity-templates",
            "authority-manifest",
            "athenaeum-config",
        }

    def test_cache_dir_durable_ledgers_are_operational_store_durable(self) -> None:
        """The §5.2 table's cache-dir 'no' (not reconstructible) rows, all eight, are
        declared 'operational'/'store-durable'. Three still sit in the cache dir; the raise
        ledgers (athenaeum#3660), the drop ledger and quarantine (athenaeum#3661) and the
        decay-sweep records (athenaeum#3662) moved into the store."""
        in_cache = (
            "spend-ledger",
            "push-records-ledger",
            "push-references-ledger",
        )
        moved = (
            "raise-acceptance-ledger",
            "raise-ledger",
            "drop-ledger",
            "drop-quarantine",
            "decay-sweep-records-ledger",
        )
        for name in in_cache + moved:
            entry = _row(name)
            assert entry.persistence_class == "operational"
            assert entry.operational_scope == "store-durable"
            if name in moved:
                assert (entry.location, entry.anchor) == ("knowledge root", "knowledge-root")
            else:
                assert (entry.location, entry.anchor) == ("cache dir", "cache")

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
        if entry.anchor in ("excluded-surface", "off-corpus-surface"):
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
        {"anchor": "knowledge-root", "interim_kind": "interim_ledger"},
        {"interim_kind": "config"},
        {"interim_kind": "interim_ledger", "target_anchor": "", "target_path": ""},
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
    assert ArtifactDeclaration(**{**base, "interim_kind": "interim_ledger"}).interim_kind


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
    # The other root kinds are the operator's quiesce sentinel and the authority manifest
    # (athenaeum#3697); the set is pinned.
    assert {k.name for k in local.kinds().values() if k.anchor == "root"} == {
        "config",
        "quiesce_marker",
        "authority_manifest",
    }
    assert local._STORE_RESIDENT == {"config", "quiesce_marker", "authority_manifest"}
    assert {e.name for e in ARTIFACT_REGISTRY if e.face == "store" and e.kind} == {
        "athenaeum-config",
        "authority-manifest",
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
    kind (``config``, ``quiesce_marker``, ``authority_manifest``) resolves."""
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
                    local.host_file(name, home=home, key="k" if kind.keyed else None)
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
    "legacy_drop_ledger": "_drops.jsonl",
    "store_intake_dispatch": "_store_intake_dispatch.jsonl",
    "legacy_raise_ledger": "_raise_ledger.jsonl",
    "legacy_raise_acceptance_ledger": "_raise_acceptance.jsonl",
    "legacy_adapter_provenance": "_adapter_provenance_records.jsonl",
    "legacy_decay_sweep_records": "_decay_sweep_records.jsonl",
    "legacy_redaction_ledger": "_redaction_ledger.jsonl",
    "pii_hazard_shadow": "pii_hazard_shadow/{key}.jsonl",
    "subject_population_reports": "1944/subject-population-{key}.jsonl",
    "hook_notice_shown": "hook_notice_shown",
    "live_session_markers": "live-session-markers",
    "storage_moves": "storage_moves",
    "undo_area": "undo",
    "legacy_drop_quarantine": "drop-quarantine",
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


# ---------------------------------------------------------------------------
# Completeness: every file or directory name constant in the source
# ---------------------------------------------------------------------------

_CONSTANT = re.compile(
    r"(_FILENAME|_DIRNAME|_DIR_NAME|_RELPATH|_NAME|_MANIFEST|_PATH|_FILE|_LEDGER)$"
)
#: The constant suffixes that are only a file or directory name when the value looks like
#: one: ``DEFAULT_AVG_INPUT_TOKENS_PER_FILE`` is an int and ``REASON_PATH = "path"`` is not a
#: path. The first four always name one.
_ALWAYS_A_NAME = ("FILENAME", "DIRNAME", "DIR_NAME", "RELPATH")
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
#: A ``.json`` / ``.jsonl`` file name written inline, as an operand of ``/`` or an argument of
#: ``Path(...)``. A value that starts with ``/`` (a URL path such as ``/.well-known/jwks.json``)
#: has a slash and so never matches.
_INLINE_JSON = re.compile(r"[\w.-]+\.jsonl?")

#: ``(module, site)`` pairs of a name that is not an athenaeum artifact, and why. Keyed by the
#: site, not the bare value, so a second module using the same name is still flagged.
OUT_OF_SCOPE: dict[tuple[str, str], str] = {
    ("storage/keep_local.py", "IGNORE_FILE"): "git's own ignore file in the uncommitted "
    "attribution folder; it holds no store content",
    ("memory_index.py", "INDEX_FILENAME"): "Claude Code's own auto-memory index (MEMORY.md), "
    "read and linted by athenaeum; the file belongs to Claude Code, not to athenaeum",
    ("pull_diagnosis.py", "NATIVE_INDEX_FILENAME"): "Claude Code's own auto-memory index "
    "(MEMORY.md), read by the pull diagnosis",
    ("doctor.py", '".claude.json"'): "Claude Code's own user configuration, read by "
    "`athenaeum doctor`",
    ("doctor.py", '"settings.json"'): "Claude Code's settings, read by `athenaeum doctor`",
    ("doctor.py", '"settings.local.json"'): "Claude Code's local project settings, read by "
    "`athenaeum doctor`",
    ("doctor.py", '"installed_plugins.json"'): "Claude Code's record of installed plugins, "
    "read by `athenaeum doctor`",
    ("librarian.py", "_WRITE_CHECK_NAME"): "written and removed at once to see whether the "
    "wiki folder takes a write; never store content",
    ("yesno.py", '"maya_config.json"'): "a model directory's own config file, read by "
    "the yes/no scorer for the worker's temperature",
    ("spend.py", '"replay.jsonl"'): "spend backtest scratch file in a tempfile directory",
    ("_cmd_push_metrics.py", '"coverage-audit-worksheet.json"'): "operator output written to "
    "the working directory",
    ("_cmd_recover_parked.py", '"recovery-state.json"'): "operator-named path beside the "
    "parked-corrections manifest",
    (
        "storage/sync_lease.py",
        "LEASE_FILE",
    ): "lease file inside the git directory, not store content",
}


def _names_a_file_or_directory(constant: str, value: str) -> bool:
    if not value or value.startswith("/") or " " in value or any(ch in value for ch in "*{}<>"):
        return False
    if constant.lstrip("_").endswith(_ALWAYS_A_NAME):
        return True
    return value.endswith(_FILE_SUFFIXES) or value.startswith(("_", "."))


def _is_path_call(node: ast.Call) -> bool:
    func = node.func
    return (isinstance(func, ast.Name) and func.id == "Path") or (
        isinstance(func, ast.Attribute) and func.attr == "Path"
    )


def _inline_literals(tree: ast.AST) -> list[str]:
    """Every string literal naming a ``.json`` / ``.jsonl`` file that is an operand of a ``/``
    BinOp or an argument of a ``Path(...)`` call."""
    found: list[str] = []
    for node in ast.walk(tree):
        operands: list[ast.expr] = []
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            operands = [node.left, node.right]
        elif isinstance(node, ast.Call) and _is_path_call(node):
            operands = list(node.args)
        for operand in operands:
            if (
                isinstance(operand, ast.Constant)
                and isinstance(operand.value, str)
                and _INLINE_JSON.fullmatch(operand.value)
            ):
                found.append(operand.value)
    return found


def _scan_constants(src: Path = SRC) -> dict[tuple[str, str], str]:
    """Every file or directory name under *src*, as ``{(module, site): value}``.

    A *constant* site is its name: a ``*_FILENAME`` / ``*_DIRNAME`` / ``*_DIR_NAME`` /
    ``*_RELPATH`` / ``*_NAME`` / ``*_MANIFEST`` / ``*_PATH`` / ``*_FILE`` / ``*_LEDGER`` string
    constant whose value names a file or directory. An *inline literal* site is the quoted
    value, ``'"_x.jsonl"'``: a ``.json`` / ``.jsonl`` name used as an operand of ``/`` or an
    argument of ``Path(...)``, which has no constant to own it. *module* is the path relative to
    *src*.
    """
    found: dict[tuple[str, str], str] = {}
    for path in sorted(src.rglob("*.py")):
        module = path.relative_to(src).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            else:
                continue
            if (
                isinstance(target, ast.Name)
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and _CONSTANT.search(target.id)
                and _names_a_file_or_directory(target.id, value.value)
            ):
                found[(module, target.id)] = value.value
        for literal in _inline_literals(tree):
            found[(module, f'"{literal}"')] = literal
    return found


def _registered_names() -> set[str]:
    return {name for entry in ARTIFACT_REGISTRY for name in entry.names}


def _owned() -> set[str]:
    return {owner for entry in ARTIFACT_REGISTRY for owner in entry.owners}


def _unaccounted(
    scan: dict[tuple[str, str], str],
    *,
    owned: set[str],
    names: set[str],
    out_of_scope: dict[tuple[str, str], str],
) -> dict[str, str]:
    """The sites of *scan* that no row accounts for, as ``{"module:site": value}``.

    A constant is accounted for by ``module:CONSTANT`` being in some row's ``owners``, never
    by its value being a name another row already has. An inline literal has no constant, so
    its value must be a name of some row. Either is also accounted for by its
    ``(module, site)`` being in ``out_of_scope``.
    """
    missing: dict[str, str] = {}
    for (module, site), value in scan.items():
        if (module, site) in out_of_scope:
            continue
        inline = site.startswith('"')
        if (inline and value in names) or (not inline and f"{module}:{site}" in owned):
            continue
        missing[f"{module}:{site}"] = value
    return missing


def test_the_scan_finds_the_constants_the_issue_names() -> None:
    found = set(_scan_constants().values())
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
    unaccounted = _unaccounted(
        _scan_constants(),
        owned=_owned(),
        names=_registered_names(),
        out_of_scope=OUT_OF_SCOPE,
    )
    assert not unaccounted, (
        "a file or directory name in the source has no row in athenaeum.storage.registry: add "
        "one (a constant goes in the row's `owners` as 'module:CONSTANT'), or add the name to "
        f"OUT_OF_SCOPE with the reason: {unaccounted}"
    )


def test_out_of_scope_sites_are_not_registered_and_are_still_in_the_source() -> None:
    registered = _registered_names()
    scan = _scan_constants()
    for (module, site), reason in OUT_OF_SCOPE.items():
        assert reason.strip(), (module, site)
        assert (module, site) in scan, f"{module}:{site} is gone from the source; drop it"
        assert scan[(module, site)] not in registered, (
            f"{module}:{site} names a registered artifact; drop it from OUT_OF_SCOPE"
        )
        assert f"{module}:{site}" not in _owned(), f"{module}:{site} has an owner now"


def test_an_out_of_scope_value_in_a_new_module_is_still_flagged(tmp_path: Path) -> None:
    src = _fake_src(
        tmp_path,
        newmod='NEW_LEDGER = "replay.jsonl"\nX_FILE = "settings.json"\n'
        'Y_FILENAME = "recovery-state.json"\n',
    )
    assert _gaps(src) == {
        "newmod.py:NEW_LEDGER": "replay.jsonl",
        "newmod.py:X_FILE": "settings.json",
        "newmod.py:Y_FILENAME": "recovery-state.json",
    }


def test_every_row_owner_names_a_constant_that_still_exists_with_a_value_in_the_rows_names() -> (
    None
):
    scan = _scan_constants()
    for entry in ARTIFACT_REGISTRY:
        for owner in entry.owners:
            module, _, constant = owner.partition(":")
            assert (module, constant) in scan, (
                f"{entry.name}: owner {owner!r} is no longer a file or directory name constant "
                "in the source; drop it from the row"
            )
            assert scan[(module, constant)] in entry.names, (
                f"{entry.name}: owner {owner!r} is {scan[(module, constant)]!r}, "
                f"which is not one of the row's names {entry.names}"
            )


def test_no_constant_is_owned_by_two_rows() -> None:
    owners = [owner for entry in ARTIFACT_REGISTRY for owner in entry.owners]
    assert len(owners) == len(set(owners))


# ---------------------------------------------------------------------------
# The scan against a fake source tree: each gap it used to have, closed
# ---------------------------------------------------------------------------


def _fake_src(tmp_path: Path, **modules: str) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    for name, text in modules.items():
        (src / f"{name}.py").write_text(text, encoding="utf-8")
    return src


def _gaps(src: Path) -> dict[str, str]:
    return _unaccounted(
        _scan_constants(src),
        owned=_owned(),
        names=_registered_names(),
        out_of_scope=OUT_OF_SCOPE,
    )


def test_scan_flags_a_new_suffix_constant(tmp_path: Path) -> None:
    src = _fake_src(
        tmp_path,
        fake='FOO_PATH = "_foo.jsonl"\nBAR_FILE = "_bar.json"\nBAZ_LEDGER = "_baz.jsonl"\n',
    )
    assert _gaps(src) == {
        "fake.py:FOO_PATH": "_foo.jsonl",
        "fake.py:BAR_FILE": "_bar.json",
        "fake.py:BAZ_LEDGER": "_baz.jsonl",
    }


def test_scan_flags_an_inline_path_literal(tmp_path: Path) -> None:
    src = _fake_src(
        tmp_path,
        fake="from pathlib import Path\n\ndef f(root):\n"
        '    return root / "_inline.jsonl", Path("_p.json")\n',
    )
    assert _gaps(src) == {
        'fake.py:"_inline.jsonl"': "_inline.jsonl",
        'fake.py:"_p.json"': "_p.json",
    }


def test_scan_flags_a_known_file_name_under_a_new_module_and_constant(tmp_path: Path) -> None:
    assert "_raise_ledger.jsonl" in _registered_names()
    src = _fake_src(tmp_path, other='X_FILENAME = "_raise_ledger.jsonl"\n')
    assert _gaps(src) == {"other.py:X_FILENAME": "_raise_ledger.jsonl"}


def test_scan_ignores_non_path_suffix_constants(tmp_path: Path) -> None:
    src = _fake_src(
        tmp_path,
        fake='DEFAULT_AVG_INPUT_TOKENS_PER_FILE = 1200\nREASON_PATH = "path"\n'
        'JWKS_PATH = "/.well-known/jwks.json"\n'
        'def f(base):\n    return base / "/.well-known/jwks.json"\n',
    )
    assert _scan_constants(src) == {}


def test_a_literal_naming_a_registered_file_is_accounted_for(tmp_path: Path) -> None:
    src = _fake_src(tmp_path, fake='def f(root):\n    return root / "_raise_ledger.jsonl"\n')
    assert _gaps(src) == {}
