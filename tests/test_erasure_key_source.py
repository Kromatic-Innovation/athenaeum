# SPDX-License-Identifier: Apache-2.0
"""Redaction-ledger location and the erasure key-source seam (athenaeum#3477).

The operator ruling of 2026-11-29: the redaction ledger's location is configurable and
defaults to the store; the key's location goes through a pluggable source, of which only the
local file, the macOS keychain and the 1Password command line exist (the last two are
athenaeum#3498, tested in ``test_erasure_key_sources_external.py``), and a source with no
implementation is refused, never replaced by the local file.
"""

from __future__ import annotations

import stat
from pathlib import Path
from typing import Any

import pytest

from athenaeum import contact_index_cache as cic
from athenaeum import erasure, identity_resolution, pii
from athenaeum import retire_targets as rt
from athenaeum.config_core import StorageConfigError, resolve_cache_dir
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import local
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage_settings import (
    IMPLEMENTED_KEY_SOURCE_TYPES,
    resolve_erasure_key_source,
    resolve_redaction_ledger_location,
)
from tests.storage.facade_support import RecordingAuthorizer, _store_locations, facade  # noqa: F401
from tests.store_support import unopened_store

LEDGER = erasure.REDACTION_LEDGER_FILENAME
MACHINE = {"erasure": {"redaction_ledger": "machine"}}


def _store(root: Path, config: Any = None) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root, config)


@pytest.fixture(autouse=True)
def _no_ambient_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ATHENAEUM_REDACTION_LEDGER", raising=False)


@pytest.fixture
def owner() -> Any:
    with acting_as(Caller.system("cli")):
        yield


def _record(key: bytes) -> erasure.RedactionLedgerRecord:
    return erasure.build_redaction_record(
        reason_code="erasure-demand",
        subject_ref=erasure.opaque_person_slug("abcd1234"),
        data_class="pii",
        memory_class="entity",
        content_hash=erasure.erasure_content_hash("a real fact", key=key),
        action_taken="store-off-corpus",
    )


# ---------------------------------------------------------------------------
# erasure.redaction_ledger
# ---------------------------------------------------------------------------


def test_redaction_ledger_defaults_to_the_store(tmp_path: Path, owner: Any) -> None:
    store = facade(tmp_path)
    cache = tmp_path / "cache"
    record = _record(erasure.load_or_create_erasure_key(cache))
    assert resolve_redaction_ledger_location(None) == "store"
    erasure.append_redaction_ledger([record], store=store)
    # Through the facade: the ``ledgers`` object, which is ``wiki/_redaction_ledger.jsonl``.
    assert record.record_id in store.ledgers.read(LEDGER).decode()
    assert (tmp_path / "knowledge" / "wiki" / LEDGER).is_file()
    assert not (cache / LEDGER).exists()
    assert not (resolve_cache_dir() / LEDGER).exists()
    rows = erasure.read_redaction_ledger(store=store)
    assert [r["record_id"] for r in rows] == [record.record_id]


def test_redaction_ledger_store_write_is_gated_by_the_facade(tmp_path: Path, owner: Any) -> None:
    store = facade(tmp_path, authorizer=RecordingAuthorizer(deny_all=True))
    record = _record(b"k" * 32)
    with pytest.raises(AccessDenied):
        erasure.append_redaction_ledger([record], store=store)
    assert not (tmp_path / "knowledge" / "wiki" / LEDGER).exists()


def test_redaction_ledger_with_no_store_is_refused_not_redirected(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    record = _record(b"k" * 32)
    for config in (None, MACHINE):
        with pytest.raises(erasure.RedactionLedgerError, match="no store was passed"):
            erasure.append_redaction_ledger([record], store=None, config=config)
        with pytest.raises(erasure.RedactionLedgerError, match="no store was passed"):
            erasure.read_redaction_ledger(store=None, config=config)
    assert not (cache / LEDGER).exists()


def test_the_retired_machine_location_writes_the_store(
    tmp_path: Path,
    owner: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """athenaeum#3662: ``machine`` still loads, writes the store, and is logged as retired."""
    store = facade(tmp_path)
    record = _record(b"k" * 32)
    monkeypatch.setattr(erasure, "_MACHINE_LOCATION_WARNED", False)
    with caplog.at_level("WARNING", logger="athenaeum.erasure"):
        erasure.append_redaction_ledger([record], store=store, config=MACHINE)
        erasure.append_redaction_ledger([], store=store, config=MACHINE)
        erasure.read_redaction_ledger(store=store, config=MACHINE)
    assert caplog.text.count("retired") == 1
    assert record.record_id in store.ledgers.read(LEDGER).decode()
    assert not (resolve_cache_dir() / LEDGER).exists()  # the suite's isolated cache dir
    rows = erasure.read_redaction_ledger(store=store, config=MACHINE)
    assert [r["record_id"] for r in rows] == [record.record_id]


def test_redaction_ledger_environment_beats_yaml_and_blank_is_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_cfg = {"erasure": {"redaction_ledger": "store"}}
    monkeypatch.setenv("ATHENAEUM_REDACTION_LEDGER", "machine")
    assert resolve_redaction_ledger_location(store_cfg) == "machine"
    monkeypatch.setenv("ATHENAEUM_REDACTION_LEDGER", "  ")
    assert resolve_redaction_ledger_location(MACHINE) == "machine"
    assert resolve_redaction_ledger_location(None) == "store"
    monkeypatch.setenv("ATHENAEUM_REDACTION_LEDGER", "")
    assert resolve_redaction_ledger_location({"erasure": {"redaction_ledger": " "}}) == "store"


@pytest.mark.parametrize("value", ["Store", "cache", "stor", "both", 3, ["store"], True])
def test_unknown_redaction_ledger_location_is_refused(value: Any) -> None:
    with pytest.raises(StorageConfigError, match="erasure.redaction_ledger"):
        resolve_redaction_ledger_location({"erasure": {"redaction_ledger": value}})


def test_unknown_redaction_ledger_location_in_the_environment_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ATHENAEUM_REDACTION_LEDGER", "elsewhere")
    with pytest.raises(StorageConfigError, match="ATHENAEUM_REDACTION_LEDGER"):
        resolve_redaction_ledger_location(None)


# ---------------------------------------------------------------------------
# erasure.key_source
# ---------------------------------------------------------------------------


def test_key_source_defaults_to_local_file_in_the_cache_and_purge_shreds(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    root = tmp_path / "knowledge"
    spec = resolve_erasure_key_source(None)
    assert (spec.type, spec.path) == ("local-file", None)
    source = erasure.key_source_from_config(None, _store(root, None), cache_dir=cache)
    assert isinstance(source, erasure.LocalFileKeySource)
    key = source.load_or_create()
    assert source.load_or_create() == key
    assert (cache / erasure.ERASURE_KEY_FILENAME).read_bytes() == key.hex().encode()
    assert stat.S_IMODE((cache / erasure.ERASURE_KEY_FILENAME).stat().st_mode) == 0o600
    before = erasure.erasure_content_hash("jane@example.invalid", key=key)

    assert source.purge() is True
    assert not (cache / erasure.ERASURE_KEY_FILENAME).exists()
    assert source.purge() is False
    after_key = source.load_or_create()
    after = erasure.erasure_content_hash("jane@example.invalid", key=after_key)
    assert after_key != key
    assert after != before  # a fingerprint made before the purge is unlinkable from one after


def test_the_frozen_wrappers_are_the_default_local_file_source(tmp_path: Path) -> None:
    key = erasure.load_or_create_erasure_key(tmp_path)
    assert erasure.LocalFileKeySource(cache_dir=tmp_path).load_or_create() == key
    assert erasure.purge_erasure_key(tmp_path) is True
    assert not erasure.resolve_erasure_key_path(tmp_path).exists()


def test_a_configured_local_file_path_holds_the_key(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    named = tmp_path / "secrets" / "erasure.key"
    config = {"erasure": {"key_source": {"type": "local-file", "path": str(named)}}}
    source = erasure.key_source_from_config(
        config, _store(tmp_path / "knowledge", config), cache_dir=cache
    )
    key = source.load_or_create()
    assert named.read_bytes() == key.hex().encode()
    assert stat.S_IMODE(named.stat().st_mode) == 0o600
    assert not (cache / erasure.ERASURE_KEY_FILENAME).exists()
    assert source.purge() is True and not named.exists()


def test_a_corrupt_key_is_refused_loudly_through_the_seam(tmp_path: Path) -> None:
    named = tmp_path / "erasure.key"
    named.write_text("not-hex", encoding="utf-8")
    source = erasure.LocalFileKeySource(named)
    with pytest.raises(erasure.ErasureKeyError, match="corrupt"):
        source.load_or_create()
    assert named.read_text(encoding="utf-8") == "not-hex"


def test_the_erasure_key_kind_is_overridable_and_still_private() -> None:
    kind = local.kind("erasure_key")
    assert kind.overridable and kind.private and kind.apis == frozenset({"secret"})


@pytest.mark.parametrize("source_type", ["bogus", "kms", "secret-service"])
def test_unimplemented_key_source_is_refused_without_fallback(
    source_type: str, tmp_path: Path
) -> None:
    cache = tmp_path / "cache"
    config = {"erasure": {"key_source": {"type": source_type}}}
    with pytest.raises(StorageConfigError, match="no implementation"):
        resolve_erasure_key_source(config)
    with pytest.raises(StorageConfigError, match="no implementation"):
        erasure.key_source_from_config(
            config, _store(tmp_path / "knowledge", config), cache_dir=cache
        )
    assert not cache.exists()  # no local file was made in its place


@pytest.mark.parametrize(
    "block",
    [
        "keychain",
        ["local-file"],
        {"type": "local-file", "account": "me"},
        {"type": ""},
        {"type": 4},
    ],
)
def test_a_malformed_key_source_block_is_refused(block: Any, tmp_path: Path) -> None:
    with pytest.raises(StorageConfigError):
        resolve_erasure_key_source({"erasure": {"key_source": block}})


def test_a_relative_key_path_is_refused(tmp_path: Path) -> None:
    with pytest.raises(StorageConfigError, match="absolute"):
        resolve_erasure_key_source({"erasure": {"key_source": {"path": "keys/erasure.key"}}})


def test_every_implemented_key_source_type_has_a_class() -> None:
    assert (
        set(erasure.KEY_SOURCE_TYPES)
        == set(IMPLEMENTED_KEY_SOURCE_TYPES)
        == {"local-file", "keychain", "1password"}
    )


# ---------------------------------------------------------------------------
# A key beside the ledger it protects
# ---------------------------------------------------------------------------


def _source(config: Any, root: Path) -> erasure.ErasureKeySource:
    return erasure.key_source_from_config(config, _store(root, config), cache_dir=root.parent / "c")


def test_local_file_key_in_the_ledgers_store_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    inside = root / "keys" / "erasure.key"
    outside = tmp_path / "keys" / "erasure.key"
    with pytest.raises(StorageConfigError, match="store location"):
        _source({"erasure": {"key_source": {"path": str(inside)}}}, root)
    # The same path is accepted when it lies outside every store.
    source = _source({"erasure": {"key_source": {"path": str(outside)}}}, root)
    assert isinstance(source, erasure.LocalFileKeySource) and source.path == outside


def test_a_key_inside_the_store_is_refused_through_symlinks_and_dotdot(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    (root / "keys").mkdir(parents=True)
    (tmp_path / "link").symlink_to(root / "keys")
    with pytest.raises(StorageConfigError, match="store location"):
        _source({"erasure": {"key_source": {"path": str(tmp_path / "link" / "k")}}}, root)
    # ``..`` through a directory that does not exist cannot be proved the same place by
    # the kernel and a textual collapse: refused at config load (athenaeum#3554).
    sneaky = tmp_path / "elsewhere" / ".." / "knowledge" / "k"
    with pytest.raises(StorageConfigError, match="'..' cannot be resolved"):
        _source({"erasure": {"key_source": {"path": str(sneaky)}}}, root)


def test_the_cache_default_inside_the_store_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "knowledge"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(root / ".cache"))
    with pytest.raises(StorageConfigError, match="store location"):
        erasure.key_source_from_config(None, _store(root, None))
    with pytest.raises(StorageConfigError, match="store location"):
        erasure.key_source_from_config(None, _store(root, None), cache_dir=root / "c")


def test_a_key_inside_an_adapter_surface_root_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    surface = tmp_path / "surface"
    config = {
        "storage": {"adapters": {"vault": {"backend": "memory", "surface_root": str(surface)}}},
        "erasure": {"key_source": {"path": str(surface / "k")}},
    }
    with pytest.raises(StorageConfigError, match="store location"):
        _source(config, root)


def test_a_key_in_the_store_is_refused_even_with_the_retired_machine_location(
    tmp_path: Path,
) -> None:
    """``machine`` once kept the ledger off the store, so a key in the store was allowed.
    It writes the store since athenaeum#3662, so the key is refused there too."""
    root = tmp_path / "knowledge"
    config = {
        "erasure": {
            "redaction_ledger": "machine",
            "key_source": {"path": str(root / "keys" / "k")},
        }
    }
    with pytest.raises(StorageConfigError, match="store location"):
        _source(config, root)
    with pytest.raises(StorageConfigError, match="store location"):
        erasure.refuse_local_key_inside_a_store(config, _store(root, config))


def test_a_key_in_a_registered_store_is_still_refused_by_the_local_face(tmp_path: Path) -> None:
    """The existing rule, unchanged: no non-config kind resolves inside a store location."""
    root = tmp_path / "knowledge"
    local._reset_store_locations()
    local.register_store_location(root)
    try:
        source = erasure.LocalFileKeySource(root / "keys" / "k")
        with pytest.raises(erasure.ErasureKeyError, match="refused"):
            source.load_or_create()
        assert not (root / "keys").exists()
    finally:
        local._reset_store_locations()


# ---------------------------------------------------------------------------
# The second key consumer
# ---------------------------------------------------------------------------


class CountingSource:
    """A key source that records every call; the key is fixed."""

    def __init__(self) -> None:
        self.loads = 0
        self.purges = 0

    def load_or_create(self) -> bytes:
        self.loads += 1
        return b"\x07" * 32

    def purge(self) -> bool:
        self.purges += 1
        return True


def _contact(root: Path, uid: str, address: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{uid}-ada.md"
    path.write_text(
        f"---\nuid: {uid}\npii: true\nemails:\n  - {address}\n---\n\nArchival.\n",
        encoding="utf-8",
    )
    return path


def test_contact_index_cache_uses_the_configured_key_source(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    contacts = tmp_path / "contacts"
    record = _contact(contacts, "aaaa1111", "ada@example.org")
    source = CountingSource()

    _, stats = cic.load_with_stats(contacts, cache, key_source=source)
    assert source.loads == 1 and not stats.key_unavailable
    assert not (cache / erasure.ERASURE_KEY_FILENAME).exists()  # the local file was not made

    assert cic.invalidate_with_key_source(contacts, cache, record, source) is True
    assert source.loads == 2
    assert not (cache / erasure.ERASURE_KEY_FILENAME).exists()

    _contact(contacts, "aaaa2222", "bea@example.org")
    cic.erase_contact_record(
        contacts, contacts / "aaaa2222-ada.md", cache_dir=cache, key_source=source
    )
    assert source.loads == 3
    assert not (cache / erasure.ERASURE_KEY_FILENAME).exists()


def test_a_key_source_that_fails_makes_the_contact_index_answer_uncached(tmp_path: Path) -> None:
    class Broken(CountingSource):
        def load_or_create(self) -> bytes:
            raise erasure.ErasureKeyError("keychain locked")

    contacts = tmp_path / "contacts"
    _contact(contacts, "aaaa1111", "ada@example.org")
    _, stats = cic.load_with_stats(contacts, tmp_path / "cache", key_source=Broken())
    assert stats.key_unavailable and not stats.wrote
    assert not (tmp_path / "cache" / erasure.ERASURE_KEY_FILENAME).exists()


CONTACTS_CONFIG: dict[str, Any] = {
    "storage": {
        "mapping": {"pii": "excluded"},
        "routes": [
            {
                "page_type": "person",
                "fields": ["emails", "phones", "former_emails", "alt_emails"],
                "to": ["excluded"],
            }
        ],
    }
}


def test_handle_resolution_reads_the_key_from_the_configured_path(
    tmp_path: Path, open_test_store
) -> None:
    knowledge = tmp_path / "knowledge"
    cache = tmp_path / "cache"
    named = tmp_path / "secrets" / "erasure.key"
    config = {**CONTACTS_CONFIG, "erasure": {"key_source": {"path": str(named)}}}
    (knowledge / "wiki").mkdir(parents=True)
    _contact(
        pii.contacts_surface_root(unopened_store(knowledge), config), "aaaa1111", "ada@example.org"
    )
    store = open_test_store(knowledge)
    result = identity_resolution.resolve_handle_query(
        store, store, "ada@example.org", config=config, cache_dir=cache
    )
    assert result is not None
    assert named.is_file()
    assert not (cache / erasure.ERASURE_KEY_FILENAME).exists()


def test_handle_resolution_with_a_refused_key_source_reads_no_key_and_makes_none(
    tmp_path: Path, open_test_store
) -> None:
    knowledge = tmp_path / "knowledge"
    cache = tmp_path / "cache"
    config = {**CONTACTS_CONFIG, "erasure": {"key_source": {"type": "bogus"}}}
    (knowledge / "wiki").mkdir(parents=True)
    _contact(
        pii.contacts_surface_root(unopened_store(knowledge), config), "aaaa1111", "ada@example.org"
    )
    store = open_test_store(knowledge)
    refused = identity_resolution.resolve_handle_query(
        store, store, "ada@example.org", config=config, cache_dir=cache
    )
    uncached = identity_resolution.resolve_handle_query(
        store, store, "ada@example.org", config=config
    )
    assert refused is not None and uncached is not None
    assert refused.to_dict() == uncached.to_dict()  # answered, from the uncached scan
    assert not (cache / erasure.ERASURE_KEY_FILENAME).exists()
    assert not (cache / local.kind("contact_index").relpath).exists()  # nothing was cached


def test_retiring_contact_records_with_a_refused_key_source_retires_nothing(
    tmp_path: Path, open_test_store
) -> None:
    report = rt.RetireRunReport()
    config = {"erasure": {"key_source": {"type": "bogus"}}}
    (tmp_path / "knowledge").mkdir()
    rt._apply_contacts(
        tmp_path / "knowledge",
        [],
        "stale",
        tmp_path / "cache",
        config,
        False,
        report,
        store=open_test_store(tmp_path / "knowledge"),
    )
    assert report.committed is False
    assert any("no implementation" in e and "nothing retired" in e for e in report.errors)


def test_retiring_contact_records_passes_the_configured_key_source_to_the_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store
) -> None:
    kr = tmp_path / "knowledge"
    record = kr / "excluded" / "cccc3333.md"
    record.parent.mkdir(parents=True)
    record.write_text("x", encoding="utf-8")
    named = tmp_path / "secrets" / "erasure.key"
    config = {
        "erasure": {"key_source": {"path": str(named)}},
        "storage": {"mapping": {"pii": "excluded"}},
    }

    class Committed:
        committed = True
        errors: list[str] = []

    monkeypatch.setattr(rt, "archive_via_two_commit_git_rm", lambda *a, **k: Committed())
    seen: list[Any] = []
    monkeypatch.setattr(rt, "invalidate_with_key_source", lambda cr, cd, p, ks: seen.append(ks))
    report = rt.RetireRunReport()
    target = rt.RetireTarget(uid="cccc3333", store="contact", paths=[record])
    rt._apply_contacts(
        kr,
        [target],
        "stale",
        tmp_path / "cache",
        config,
        False,
        report,
        store=open_test_store(kr),
    )
    assert report.errors == []
    assert len(seen) == 1
    assert isinstance(seen[0], erasure.LocalFileKeySource) and seen[0].path == named


# ---------------------------------------------------------------------------
# Purge reaches the configured source
# ---------------------------------------------------------------------------


def test_purge_configured_erasure_key_deletes_the_configured_file_not_the_cache_default(
    tmp_path: Path,
) -> None:
    cache = tmp_path / "cache"
    root = tmp_path / "knowledge"
    named = tmp_path / "secrets" / "erasure.key"
    config = {"erasure": {"key_source": {"path": str(named)}}}
    default_key = erasure.load_or_create_erasure_key(cache)
    erasure.key_source_from_config(config, _store(root, config), cache_dir=cache).load_or_create()
    assert named.is_file()

    assert erasure.purge_configured_erasure_key(config, _store(root, config), cache_dir=cache)
    assert not named.exists()
    assert erasure.load_or_create_erasure_key(cache) == default_key  # cache default untouched
    assert not erasure.purge_configured_erasure_key(config, _store(root, config), cache_dir=cache)


def test_purge_configured_erasure_key_refuses_a_refused_configuration(tmp_path: Path) -> None:
    config = {"erasure": {"key_source": {"type": "bogus"}}}
    with pytest.raises(StorageConfigError, match="no implementation"):
        erasure.purge_configured_erasure_key(config, _store(tmp_path / "knowledge", config))


def test_a_corrupt_key_error_names_the_purge_that_reaches_it(tmp_path: Path) -> None:
    named = tmp_path / "erasure.key"
    named.write_text("not-hex", encoding="utf-8")
    with pytest.raises(erasure.ErasureKeyError, match="purge_configured_erasure_key"):
        erasure.LocalFileKeySource(named).load_or_create()


# ---------------------------------------------------------------------------
# Identity, not strings: case aliases, and a symlink followed by ..
# ---------------------------------------------------------------------------


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "CaseProbe"
    probe.mkdir()
    return (directory / "caseprobe").exists()


def test_a_case_alias_of_the_store_is_refused_for_a_named_path(tmp_path: Path) -> None:
    if not _case_insensitive(tmp_path):
        pytest.skip("case-sensitive volume: a case alias is a different directory")
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    alias = tmp_path / "KNOWLEDGE" / "keys" / "k"
    with pytest.raises(StorageConfigError, match="store location"):
        _source({"erasure": {"key_source": {"path": str(alias)}}}, root)
    # The local face refuses it too once the store is registered.
    local._reset_store_locations()
    local.register_store_location(root)
    try:
        with pytest.raises(erasure.ErasureKeyError, match="refused"):
            erasure.LocalFileKeySource(alias).load_or_create()
        assert not (root / "keys" / "k").exists()
    finally:
        local._reset_store_locations()


def test_a_case_alias_of_the_store_is_refused_for_the_cache_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not _case_insensitive(tmp_path):
        pytest.skip("case-sensitive volume: a case alias is a different directory")
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "Knowledge" / ".cache"))
    with pytest.raises(StorageConfigError, match="store location"):
        erasure.key_source_from_config(None, _store(root, None))


def test_a_case_alias_of_a_store_not_yet_created_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"  # not created: a first run, before the store exists
    alias = tmp_path / "KNOWLEDGE" / "keys" / "k"
    plain = root / "keys" / "k"
    paths_in_the_store = [plain]
    if _case_insensitive(tmp_path):  # on a case-sensitive volume the alias is another directory
        paths_in_the_store.append(alias)
    for path in paths_in_the_store:
        with pytest.raises(StorageConfigError, match="store location"):
            _source({"erasure": {"key_source": {"path": str(path)}}}, root)
    other = tmp_path / "elsewhere" / "k"
    assert _source({"erasure": {"key_source": {"path": str(other)}}}, root).purge() is False


def test_a_symlink_followed_by_dotdot_is_refused_at_config_load(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (tmp_path / "elsewhere" / "deep").mkdir(parents=True)
    (tmp_path / "a").symlink_to(tmp_path / "elsewhere" / "deep")
    # ``a/..`` is ``elsewhere`` for the kernel and <tmp> for a textual collapse: the key
    # path is ambiguous, so it is refused before any consumer sees it (athenaeum#3554).
    ambiguous = tmp_path / "a" / ".." / "free" / "k"
    with pytest.raises(StorageConfigError, match="'..' cannot be resolved"):
        _source({"erasure": {"key_source": {"path": str(ambiguous)}}}, root)
    assert not (root / "free").exists() and not (tmp_path / "free").exists()
    # Reaching the store through a symlink is refused.
    (tmp_path / "elsewhere" / "knowledge_link").symlink_to(root)
    via = tmp_path / "elsewhere" / "knowledge_link" / "k"
    with pytest.raises(StorageConfigError, match="store location"):
        _source({"erasure": {"key_source": {"path": str(via)}}}, root)
