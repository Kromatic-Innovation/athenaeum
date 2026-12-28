# SPDX-License-Identifier: Apache-2.0
"""The macOS Keychain and 1Password erasure key sources (athenaeum#3498).

Neither a real keychain nor a real 1Password account is touched: the keychain source is
given an in-memory ``keyring`` backend, and the 1Password source runs a fake ``op`` script
found on a temporary ``PATH``.
"""

from __future__ import annotations

import importlib
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import keyring.errors as keyring_errors
import pytest
from keyring.backend import KeyringBackend

from athenaeum import contact_index_cache, erasure
from athenaeum.config_core import StorageConfigError
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import local
from athenaeum.storage_settings import (
    erasure_key_source_ref,
    resolve_erasure_key_source,
)

REF = "op://Private/athenaeum-erasure/password"
CONFIG_1P = {"erasure": {"key_source": {"type": "1password", "ref": REF}}}
CONFIG_KEYCHAIN = {"erasure": {"key_source": {"type": "keychain"}}}


def _store(root: Path, config: Any = None) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root, config)


def _source(config: Any, tmp_path: Path) -> erasure.ErasureKeySource:
    return erasure.key_source_from_config(
        config, _store(tmp_path / "knowledge", config), cache_dir=tmp_path / "cache"
    )


def _shreds(source: erasure.ErasureKeySource) -> None:
    """The shredding counter-example: a fingerprint made before a purge does not match after."""
    first = source.load_or_create()
    before = erasure.erasure_content_hash("a real fact", key=first)
    assert source.load_or_create() == first  # stable until purged
    assert source.purge() is True
    second = source.load_or_create()
    assert second != first
    assert erasure.erasure_content_hash("a real fact", key=second) != before
    assert source.purge() is True
    assert source.purge() is False  # nothing left to delete


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_the_new_types_resolve_and_take_only_their_own_keys() -> None:
    assert resolve_erasure_key_source(CONFIG_KEYCHAIN).type == "keychain"
    assert resolve_erasure_key_source(CONFIG_1P).type == "1password"
    assert erasure_key_source_ref(CONFIG_1P) == REF
    for block in (
        {"type": "keychain", "path": "/x/key"},
        {"type": "keychain", "ref": REF},
        {"type": "1password", "ref": REF, "path": "/x/key"},
        {"type": "local-file", "ref": REF},
    ):
        with pytest.raises(StorageConfigError, match="takes only"):
            resolve_erasure_key_source({"erasure": {"key_source": block}})


@pytest.mark.parametrize(
    "ref",
    [
        None,
        "",
        "   ",
        4,
        "Private/item/password",
        "op://Private/item",
        "op://Private/item/section/password",
        "op://Private//password",
        "op://Private/my item/password",
        "op://Private/item/pass\nword",
    ],
)
def test_a_1password_source_needs_a_well_formed_reference(ref: Any) -> None:
    block: dict[str, Any] = {"type": "1password"}
    if ref is not None:
        block["ref"] = ref
    with pytest.raises(StorageConfigError, match="erasure.key_source.ref"):
        resolve_erasure_key_source({"erasure": {"key_source": block}})


def test_the_registry_builds_each_new_source() -> None:
    assert isinstance(
        erasure.KEY_SOURCE_TYPES["keychain"](
            resolve_erasure_key_source(CONFIG_KEYCHAIN), None, CONFIG_KEYCHAIN
        ),
        erasure.KeychainKeySource,
    )
    assert isinstance(
        erasure.KEY_SOURCE_TYPES["1password"](
            resolve_erasure_key_source(CONFIG_1P), None, CONFIG_1P
        ),
        erasure.OnePasswordKeySource,
    )


# ---------------------------------------------------------------------------
# macOS Keychain
# ---------------------------------------------------------------------------


class MemoryBackend(KeyringBackend):
    """An in-memory ``keyring`` backend: a stand-in for the macOS one."""

    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        super().__init__()
        self.items: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.items.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.items[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.items:
            raise keyring_errors.PasswordDeleteError("no such item")
        del self.items[(service, username)]


class FailingBackend(MemoryBackend):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    def get_password(self, service: str, username: str) -> str | None:
        raise self.error


def test_keychain_loads_creates_and_purges_under_a_fixed_item() -> None:
    backend = MemoryBackend()
    source = erasure.KeychainKeySource(backend=backend)
    assert backend.items == {}
    key = source.load_or_create()
    assert len(key) == 32
    assert list(backend.items) == [(erasure.KEYCHAIN_SERVICE, erasure.KEYCHAIN_ACCOUNT)]
    assert backend.items[(erasure.KEYCHAIN_SERVICE, erasure.KEYCHAIN_ACCOUNT)] == key.hex()
    assert erasure.KeychainKeySource(backend=backend).load_or_create() == key


def test_a_keychain_purge_shreds() -> None:
    _shreds(erasure.KeychainKeySource(backend=MemoryBackend()))


def test_a_corrupt_keychain_item_is_refused_not_replaced() -> None:
    backend = MemoryBackend()
    backend.items[(erasure.KEYCHAIN_SERVICE, erasure.KEYCHAIN_ACCOUNT)] = "not-hex"
    source = erasure.KeychainKeySource(backend=backend)
    with pytest.raises(erasure.ErasureKeyError, match="corrupt"):
        source.load_or_create()
    assert backend.items[(erasure.KEYCHAIN_SERVICE, erasure.KEYCHAIN_ACCOUNT)] == "not-hex"
    assert source.purge() is True  # the explicit way out
    assert len(source.load_or_create()) == 32


@pytest.mark.parametrize(
    "error", [keyring_errors.KeyringLocked("locked secret-1234"), RuntimeError("secret-1234")]
)
def test_a_keychain_backend_error_is_refused_without_its_message(error: Exception) -> None:
    source = erasure.KeychainKeySource(backend=FailingBackend(error))
    with pytest.raises(erasure.ErasureKeyError) as caught:
        source.load_or_create()
    assert "secret-1234" not in str(caught.value)
    with pytest.raises(erasure.ErasureKeyError):
        source.purge()


def test_the_keychain_is_refused_off_macos_without_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    source = _source(CONFIG_KEYCHAIN, tmp_path)
    for call in (source.load_or_create, source.purge):
        with pytest.raises(erasure.ErasureKeyError, match="only available on macOS"):
            call()
    assert not (tmp_path / "cache").exists()  # no local file in its place


def test_the_keychain_without_the_extra_is_refused_with_the_install_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    real_import = importlib.import_module

    def no_keyring(name: str, *args: Any, **kw: Any) -> Any:
        if name == "keyring" or name.startswith("keyring."):
            raise ImportError("No module named 'keyring'")
        return real_import(name, *args, **kw)

    monkeypatch.setattr(importlib, "import_module", no_keyring)
    with pytest.raises(erasure.ErasureKeyError, match=r"athenaeum\[keychain\]"):
        _source(CONFIG_KEYCHAIN, tmp_path).load_or_create()
    assert not (tmp_path / "cache").exists()


def test_the_keychain_backend_is_pinned_whatever_the_environment_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from keyring.backends import macOS

    class Pinned(MemoryBackend):
        pass

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(macOS, "Keyring", Pinned)
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/nonexistent")
    assert isinstance(local.keychain("s", "a")._keyring(), Pinned)
    source = erasure.KeychainKeySource()
    assert len(source.load_or_create()) == 32  # stored in the pinned class, not a null backend


# ---------------------------------------------------------------------------
# 1Password, through a fake `op`
# ---------------------------------------------------------------------------

FAKE_OP = f"""#!{sys.executable}
import json, os, sys, time
state = os.environ["FAKE_OP_STATE"]
mode = os.environ.get("FAKE_OP_MODE", "ok")
args = sys.argv[1:]
stdin = sys.stdin.read()
with open(os.path.join(state, "calls.jsonl"), "a") as log:
    log.write(json.dumps({{"argv0": sys.argv[0], "args": args, "stdin": stdin}}) + "\\n")
if mode == "signedout":
    sys.exit(1)
if mode == "timeout":
    time.sleep(10)
items_path = os.path.join(state, "items.json")
items = json.load(open(items_path)) if os.path.exists(items_path) else []
def save():
    json.dump(items, open(items_path, "w"))
if args[:2] == ["item", "list"]:
    print(json.dumps([{{"id": i["id"], "title": i["title"]}} for i in items]))
elif args[:1] == ["read"]:
    if mode == "readfails":
        sys.exit(1)
    if mode == "empty":
        sys.exit(0)
    if mode == "wrongread":
        sys.stdout.write("f" * 64)
        sys.exit(0)
    for i in items:
        sys.stdout.write(i["fields"][0]["value"])
        break
    else:
        sys.exit(1)
elif args[:2] == ["item", "create"]:
    if "-" not in args:
        sys.exit(1)
    template = json.loads(stdin)
    template["id"] = "id" + str(len(items) + 1)
    items.append(template)
    save()
elif args[:2] == ["item", "delete"]:
    items[:] = [i for i in items if i["id"] != args[2]]
    save()
else:
    sys.exit(2)
"""


@pytest.fixture
def op(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake ``op`` first on ``PATH``; returns its state directory."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "op"
    script.write_text(FAKE_OP, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    state = tmp_path / "op-state"
    state.mkdir()
    monkeypatch.setenv("FAKE_OP_STATE", str(state))
    monkeypatch.delenv("FAKE_OP_MODE", raising=False)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return state


def _calls(state: Path) -> list[dict[str, Any]]:
    path = state / "calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _items(state: Path) -> list[dict[str, Any]]:
    path = state / "items.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def test_1password_creates_the_item_and_loads_it_again(op: Path, tmp_path: Path) -> None:
    source = _source(CONFIG_1P, tmp_path)
    key = source.load_or_create()
    [item] = _items(op)
    assert item["title"] == "athenaeum-erasure"
    assert item["fields"][0]["id"] == "password"
    assert item["fields"][0]["value"] == key.hex()
    assert _source(CONFIG_1P, tmp_path).load_or_create() == key
    assert len(_items(op)) == 1  # the second load read, it did not create


def test_1password_never_puts_the_key_in_an_argument_list(op: Path, tmp_path: Path) -> None:
    key = _source(CONFIG_1P, tmp_path).load_or_create()
    calls = _calls(op)
    assert calls
    for call in calls:
        assert key.hex() not in " ".join(call["args"])
        assert os.path.isabs(call["argv0"])
        if call["args"][:1] != ["item"] or call["args"][1] != "create":
            assert call["stdin"] == ""  # standard input is closed for everything but create
    create = next(c for c in calls if c["args"][:2] == ["item", "create"])
    assert key.hex() in create["stdin"]


def test_a_1password_purge_shreds(op: Path, tmp_path: Path) -> None:
    _shreds(_source(CONFIG_1P, tmp_path))
    assert _items(op) == []  # deleted, not archived
    assert not any(c["args"][:2] == ["item", "archive"] for c in _calls(op))


def test_1password_signed_out_is_refused_and_creates_nothing(
    op: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_OP_MODE", "signedout")
    source = _source(CONFIG_1P, tmp_path)
    for call in (source.load_or_create, source.purge):
        with pytest.raises(erasure.ErasureKeyError, match="signed out"):
            call()
    assert _items(op) == []
    assert not (tmp_path / "cache").exists()  # no local file in its place


def test_1password_without_op_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(erasure.ErasureKeyError, match="not found"):
        _source(CONFIG_1P, tmp_path).load_or_create()
    assert not (tmp_path / "cache").exists()


def test_1password_timeout_is_refused(
    op: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_OP_MODE", "timeout")
    source = erasure.OnePasswordKeySource(REF, timeout=0.5)
    with pytest.raises(erasure.ErasureKeyError, match="timed out"):
        source.load_or_create()


@pytest.mark.parametrize("mode", ["readfails", "empty"])
def test_an_unreadable_1password_item_is_refused_not_replaced(
    mode: str, op: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _source(CONFIG_1P, tmp_path).load_or_create()
    monkeypatch.setenv("FAKE_OP_MODE", mode)
    with pytest.raises(erasure.ErasureKeyError):
        _source(CONFIG_1P, tmp_path).load_or_create()
    assert [i["fields"][0]["value"] for i in _items(op)] == [key.hex()]  # untouched


def test_a_corrupt_1password_item_is_refused_not_replaced(op: Path, tmp_path: Path) -> None:
    source = _source(CONFIG_1P, tmp_path)
    source.load_or_create()
    items = _items(op)
    items[0]["fields"][0]["value"] = "not-hex"
    (op / "items.json").write_text(json.dumps(items), encoding="utf-8")
    with pytest.raises(erasure.ErasureKeyError, match="corrupt"):
        source.load_or_create()
    assert _items(op)[0]["fields"][0]["value"] == "not-hex"
    assert source.purge() is True


def test_two_matching_1password_items_are_refused(op: Path, tmp_path: Path) -> None:
    (op / "items.json").write_text(
        json.dumps(
            [
                {"id": "a", "title": "athenaeum-erasure", "fields": [{"value": "0" * 64}]},
                {"id": "b", "title": "athenaeum-erasure", "fields": [{"value": "1" * 64}]},
            ]
        ),
        encoding="utf-8",
    )
    source = _source(CONFIG_1P, tmp_path)
    for call in (source.load_or_create, source.purge):
        with pytest.raises(erasure.ErasureKeyError, match="2 1Password items"):
            call()
    assert len(_items(op)) == 2


def test_1password_errors_and_logs_never_carry_key_material(
    op: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    key = _source(CONFIG_1P, tmp_path).load_or_create()
    monkeypatch.setenv("FAKE_OP_MODE", "readfails")
    with pytest.raises(erasure.ErasureKeyError) as caught:
        _source(CONFIG_1P, tmp_path).load_or_create()
    assert key.hex() not in str(caught.value)
    assert key.hex() not in caplog.text


def test_the_configured_purge_reaches_the_new_sources(
    op: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(CONFIG_1P, tmp_path)
    source.load_or_create()
    assert erasure.purge_configured_erasure_key(
        CONFIG_1P, _store(tmp_path / "knowledge", CONFIG_1P), cache_dir=tmp_path / "cache"
    )
    assert _items(op) == []


def test_1password_create_passes_the_stdin_marker(op: Path, tmp_path: Path) -> None:
    _source(CONFIG_1P, tmp_path).load_or_create()
    create = next(c for c in _calls(op) if c["args"][:2] == ["item", "create"])
    assert "-" in create["args"]


def test_a_relative_path_hit_for_op_is_refused(
    op: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    monkeypatch.chdir(bin_dir)
    monkeypatch.setenv("PATH", f":{os.environ['PATH']}")  # an empty entry means the cwd
    with pytest.raises(erasure.ErasureKeyError, match="relative"):
        _source(CONFIG_1P, tmp_path).load_or_create()
    assert _calls(op) == []


def test_a_timeout_carries_no_cause(op: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_OP_MODE", "timeout")
    with pytest.raises(erasure.ErasureKeyError) as caught:
        erasure.OnePasswordKeySource(REF, timeout=0.5).load_or_create()
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_a_read_back_that_differs_discards_the_new_item(
    op: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_OP_MODE", "wrongread")
    with pytest.raises(erasure.ErasureKeyError, match="did not return the new key"):
        _source(CONFIG_1P, tmp_path).load_or_create()
    assert _items(op) == []
    assert any(c["args"][:2] == ["item", "delete"] for c in _calls(op))


def test_an_unreadable_read_back_discards_the_new_item(
    op: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_OP_MODE", "readfails")
    with pytest.raises(erasure.ErasureKeyError):
        _source(CONFIG_1P, tmp_path).load_or_create()
    assert _items(op) == []


def test_a_dash_prefixed_1password_item_id_is_refused(op: Path, tmp_path: Path) -> None:
    (op / "items.json").write_text(
        json.dumps([{"id": "-x", "title": "athenaeum-erasure", "fields": [{"value": "0" * 64}]}]),
        encoding="utf-8",
    )
    source = _source(CONFIG_1P, tmp_path)
    for call in (source.load_or_create, source.purge):
        with pytest.raises(erasure.ErasureKeyError, match="unusable item id"):
            call()
    assert not any(c["args"][:2] == ["item", "delete"] for c in _calls(op))


def test_a_keychain_whose_api_failed_to_import_is_a_refusal() -> None:
    source = erasure.KeychainKeySource(backend=FailingBackend(NameError("api")))
    with pytest.raises(erasure.ErasureKeyError):
        source.load_or_create()


def test_loading_a_key_never_creates_one(op: Path, tmp_path: Path) -> None:
    keychain = MemoryBackend()
    sources = [
        erasure.KeychainKeySource(backend=keychain),
        _source(CONFIG_1P, tmp_path),
        erasure.LocalFileKeySource(cache_dir=tmp_path / "cache"),
    ]

    assert [source.load() for source in sources] == [None, None, None]
    assert keychain.items == {}
    assert _items(op) == []
    assert not erasure.LocalFileKeySource(cache_dir=tmp_path / "cache").path.exists()
    assert [source.load() for source in sources if source.load_or_create()] == [
        source.load_or_create() for source in sources
    ]


def _null_uid(cache: Path, contacts: Path) -> None:
    """Make the record index cache one an earlier release wrote: a null uid."""
    path = contact_index_cache.cache_path(contacts, cache)
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["records"]["anon.md"][1] = None
    path.write_text(json.dumps(stored), encoding="utf-8")


def test_a_damaged_index_cache_stops_asking_a_key_command_that_fails(
    op: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contacts, cache = tmp_path / "records", tmp_path / "cache"
    contacts.mkdir()
    (contacts / "anon.md").write_text("---\nemails: [a@example.org]\n---\n", encoding="utf-8")
    (contacts / "one.md").write_text("---\nuid: u1\n---\n", encoding="utf-8")
    source = _source(CONFIG_1P, tmp_path)
    with acting_as(Caller.system("cli")):
        contact_index_cache.load_with_stats(contacts, cache, key_source=source)
        _null_uid(cache, contacts)
        monkeypatch.setenv("FAKE_OP_MODE", "signedout")
        asked = len(_calls(op))

        counts = []
        for _ in range(3):
            index, _ = contact_index_cache.load_with_stats(
                contacts, cache, key_source=source, uid_only=True
            )
            assert index.by_uid("u1") == contacts / "one.md"
            counts.append(len(_calls(op)) - asked)

        (contacts / "two.md").write_text("---\nuid: u2\n---\n", encoding="utf-8")
        for _ in range(3):
            contact_index_cache.load_with_stats(contacts, cache, key_source=source, uid_only=True)

    assert counts == [1, 1, 1]  # asked while rebuilding, and not again
    assert len(_calls(op)) - asked == 2  # once more for the added record


@pytest.mark.parametrize("state", ["missing", "another-format"])
def test_a_cache_with_nothing_to_keep_is_written_although_the_key_fails(
    state: str, op: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contacts, cache = tmp_path / "records", tmp_path / "cache"
    contacts.mkdir()
    (contacts / "one.md").write_text("---\nuid: u1\n---\n", encoding="utf-8")
    source = _source(CONFIG_1P, tmp_path)
    with acting_as(Caller.system("cli")):
        if state == "another-format":
            contact_index_cache.load_with_stats(contacts, cache, key_source=source)
            path = contact_index_cache.cache_path(contacts, cache)
            stored = json.loads(path.read_text(encoding="utf-8"))
            stored["format"] = 1
            path.write_text(json.dumps(stored), encoding="utf-8")
        monkeypatch.setenv("FAKE_OP_MODE", "signedout")
        asked = len(_calls(op))

        for _ in range(20):
            index, _ = contact_index_cache.load_with_stats(
                contacts, cache, key_source=source, uid_only=True
            )
            assert index.by_uid("u1") == contacts / "one.md"

    assert len(_calls(op)) - asked == 1


@pytest.mark.parametrize("trouble", ["unreadable", "a-record-changed"])
def test_a_cache_with_digests_is_not_overwritten_when_the_key_fails(
    trouble: str, op: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contacts, cache = tmp_path / "records", tmp_path / "cache"
    contacts.mkdir()
    (contacts / "one.md").write_text(
        "---\nuid: u1\nemails: [a@example.org]\n---\n", encoding="utf-8"
    )
    source = _source(CONFIG_1P, tmp_path)
    with acting_as(Caller.system("cli")):
        contact_index_cache.load_with_stats(contacts, cache, key_source=source)
        path = contact_index_cache.cache_path(contacts, cache)
        stored = path.read_bytes()
        monkeypatch.setenv("FAKE_OP_MODE", "signedout")
        if trouble == "unreadable":
            path.chmod(0)
        else:
            (contacts / "one.md").write_text(
                "---\nuid: u1\nemails: [b@example.org]\n---\n", encoding="utf-8"
            )

        index, stats = contact_index_cache.load_with_stats(
            contacts, cache, key_source=source, uid_only=True
        )

    assert index.by_uid("u1") == contacts / "one.md"
    assert stats.wrote is False
    path.chmod(0o600)
    assert path.read_bytes() == stored
