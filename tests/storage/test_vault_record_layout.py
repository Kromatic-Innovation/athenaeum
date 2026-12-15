# SPDX-License-Identifier: Apache-2.0
"""The page-owned vault record layout primitives (athenaeum#3664, PR1).

``records/<page type>/<uid>/<id>.md`` is built and validated here, matched by the vault
record name so it never enters the undo cache, and spared by the vault sweep. Nothing
writes the key yet.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from athenaeum.storage import registry, txn
from athenaeum.storage.backend import Key
from athenaeum.storage.screen import (
    PageOwner,
    ScreeningError,
    owner_record_key,
    unowned_record_key,
    vault_record_key,
)
from tests.storage.txn_support import (
    HOME,
    VAULT,
    extract_hash,
    make_env,
    vault_key,
)

UID = "0123456789abcdef"
RID = "ab" * 16
CLASS_RID = "cd" * 16


def test_owner_record_key_is_records_type_uid_id_md() -> None:
    assert owner_record_key(PageOwner("person", UID), RID) == Key(
        "pages", f"records/person/{UID}/{RID}.md"
    )
    assert owner_record_key(PageOwner("my-type_2", "01234567"), RID).name == (
        f"records/my-type_2/01234567/{RID}.md"
    )


def test_the_unowned_key_is_unchanged_and_vault_record_key_is_its_alias() -> None:
    key = Key("pages", f"sensitivity/secret/{RID}.md")
    assert unowned_record_key("secret", RID) == key
    assert vault_record_key("secret", RID) == key


@pytest.mark.parametrize(
    "page_type",
    [
        "",
        "..",
        "a/b",
        "../x",
        "a b",
        "a\\b",
        "a\x00b",
        ".",
        "é",
        "a.b",
        "Person",
        "PERSON",
        "_schema",
        "-x",
        "1type",
        "a" * 65,
    ],
)
def test_owner_refuses_unsafe_page_type(page_type: str) -> None:
    with pytest.raises(ScreeningError):
        PageOwner(page_type, UID)


@pytest.mark.parametrize(
    "uid",
    [
        "",
        "..",
        "../etc",
        "a/b",
        "0123456",
        "0123456789abcde",
        "0123456789abcdef0",
        "ABCDEF01",
        "g" * 8,
    ],
)
def test_owner_refuses_unsafe_page_uid(uid: str) -> None:
    with pytest.raises(ScreeningError):
        PageOwner("person", uid)


@pytest.mark.parametrize(
    "record_id",
    ["", "..", "../x", "a/b", "ab" * 15, "ab" * 17, "AB" * 16, "g" * 32, RID + ".md", f"{RID}/.."],
)
def test_owner_record_key_refuses_a_bad_record_id(record_id: str) -> None:
    with pytest.raises(ScreeningError):
        owner_record_key(PageOwner("person", UID), record_id)


def test_owner_record_key_needs_a_page_owner() -> None:
    with pytest.raises(ScreeningError):
        owner_record_key(("person", UID), RID)  # type: ignore[arg-type]


def test_vault_record_name_matches_owner_and_unowned_keys() -> None:
    name = registry.VAULT_RECORD_NAME
    assert name.search(owner_record_key(PageOwner("person", UID), RID).name)
    assert name.search(f"vault/records/person/{UID}/{RID}.md")
    assert name.search(unowned_record_key("secret", RID).name)
    # a transaction vault version (content hash, no suffix) is not a record name
    assert not name.search(f"records/person/{UID}/{'ab' * 32}")
    assert not name.search(f"records/person/{UID}/{RID}.txt")
    assert not name.search(f"records/person/{UID}/extra/{RID}.md")
    assert not name.search(f"records/person/../{RID}.md")


@pytest.mark.parametrize("namespace", ["pages", ""])
def test_no_undo_entry_for_an_owner_keyed_record(namespace: str) -> None:
    name = owner_record_key(PageOwner("person", UID), RID).name
    if not namespace:
        name = f"vault/{name}"
    assert registry.undo_treatment(namespace, name) == registry.UNDO_EXEMPT


def test_a_record_outside_a_declared_location_is_opaque() -> None:
    name = f"vault/records/person/{UID}/{RID}.md"
    assert registry.privacy_treatment("", name) == registry.OPAQUE


def test_sweep_vault_never_deletes_a_routed_value_record(tmp_path: Path) -> None:
    env = make_env("memory", tmp_path)
    owned = owner_record_key(PageOwner("person", UID), RID)
    unowned = unowned_record_key("secret", CLASS_RID)
    env.vault.put(owned, b"value-owned", expect=None)
    env.vault.put(unowned, b"value-unowned", expect=None)
    orphan = b"orphan version"
    env.vault.put(vault_key("note", "o1", orphan), orphan, expect=None)
    env.home.put(Key("pages", "p.md"), b"a page that references nothing", expect=None)
    removed = txn.sweep(
        env.vault,
        VAULT,
        env.take,
        page_sources={HOME: env.home, VAULT: env.vault},
        extract=extract_hash,
        home=env.home,
        now=time.time() + txn.GRACE_SECONDS + 10,
        pause=0,
    )
    assert removed == [txn.vault_name("note", "o1", orphan)]  # the orphan version still goes
    assert env.vault.read(owned) == b"value-owned"
    assert env.vault.read(unowned) == b"value-unowned"


def test_the_sweep_guard_also_covers_unowned_records_when_the_prefix_reaches_them(
    tmp_path: Path,
) -> None:
    """The default prefix never lists ``sensitivity/``; a wider one does, and the guard holds."""
    env = make_env("memory", tmp_path)
    unowned = unowned_record_key("secret", CLASS_RID)
    env.vault.put(unowned, b"value-unowned", expect=None)
    removed = txn.sweep(
        env.vault,
        VAULT,
        env.take,
        page_sources={HOME: env.home},
        extract=extract_hash,
        home=env.home,
        prefix="",
        now=time.time() + txn.GRACE_SECONDS + 10,
        pause=0,
    )
    assert removed == []
    assert env.vault.read(unowned) == b"value-unowned"


def test_delete_batch_skips_record_names_even_when_handed_them(tmp_path: Path) -> None:
    """The second guard, at the delete: a record name given to ``_delete_batch`` survives."""
    env = make_env("memory", tmp_path)
    owned = owner_record_key(PageOwner("person", UID), RID)
    data = b"orphan version"
    version = vault_key("note", "o1", data)
    env.vault.put(owned, b"value-owned", expect=None)
    env.vault.put(version, data, expect=None)
    cursors = {HOME: b_changes(env.home)}
    held = env.take()
    try:
        removed = txn._delete_batch(
            env.vault,
            VAULT,
            held,
            [owned.name, version.name],
            set(),
            cursors,
            {HOME: env.home},
            extract_hash,
            env.home,
            "pages",
            (env.vault, "pages", "records/"),
            time.time() + txn.GRACE_SECONDS + 10,
            txn.GRACE_SECONDS,
        )
    finally:
        held.release()
    assert removed == [version.name]
    assert env.vault.read(owned) == b"value-owned"


def b_changes(backend: object) -> str:
    from athenaeum.storage import backend as b

    return b.changes(backend, "pages").cursor  # type: ignore[arg-type]
