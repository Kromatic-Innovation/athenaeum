# SPDX-License-Identifier: Apache-2.0
"""Where a vault record is: one layout, matched by its name so that it never enters the undo
cache, and spared by the vault sweep (athenaeum#3664, athenaeum#4001)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from athenaeum.storage import registry, screen, txn
from athenaeum.storage.backend import Key
from athenaeum.storage.screen import (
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


def test_the_unowned_key_is_unchanged_and_vault_record_key_is_its_alias() -> None:
    key = Key("pages", f"sensitivity/secret/{RID}.md")
    assert unowned_record_key("secret", RID) == key
    assert vault_record_key("secret", RID) == key


def test_only_one_page_keyed_layout() -> None:
    """A record is found by its class and id. The other layout had a reader and no writer."""
    assert not hasattr(screen, "owner_record_key") and not hasattr(screen, "PageOwner")
    src = Path(txn.__file__).parents[1]
    calls = [p.name for p in src.rglob("*.py") if ".put_vault(" in p.read_text(encoding="utf-8")]
    assert calls == []


def test_vault_record_name_matches_the_one_layout() -> None:
    name = registry.VAULT_RECORD_NAME
    assert name.search(unowned_record_key("secret", RID).name)
    assert name.search(f"vault/sensitivity/secret/{RID}.md")
    # a transaction vault version (content hash, no suffix) is not a record name
    assert not name.search(f"records/person/{UID}/{'ab' * 32}")
    assert not name.search(f"records/person/{UID}/{RID}.md")
    assert not name.search(f"sensitivity/secret/{RID}.txt")
    assert not name.search(f"sensitivity/../{RID}.md")


@pytest.mark.parametrize("namespace", ["pages", ""])
def test_no_undo_entry_for_a_record(namespace: str) -> None:
    name = unowned_record_key("secret", RID).name
    if not namespace:
        name = f"vault/{name}"
    assert registry.undo_treatment(namespace, name) == registry.UNDO_EXEMPT


def test_a_record_outside_a_declared_location_is_opaque() -> None:
    assert registry.privacy_treatment("", f"vault/sensitivity/secret/{RID}.md") == registry.OPAQUE


def test_sweep_vault_never_deletes_a_routed_value_record(tmp_path: Path) -> None:
    env = make_env("memory", tmp_path)
    unowned = unowned_record_key("secret", CLASS_RID)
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
    record = unowned_record_key("secret", RID)
    data = b"orphan version"
    version = vault_key("note", "o1", data)
    env.vault.put(record, b"value", expect=None)
    env.vault.put(version, data, expect=None)
    cursors = {HOME: b_changes(env.home)}
    held = env.take()
    try:
        removed = txn._delete_batch(
            env.vault,
            VAULT,
            held,
            [record.name, version.name],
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
    assert env.vault.read(record) == b"value"


def b_changes(backend: object) -> str:
    from athenaeum.storage import backend as b

    return b.changes(backend, "pages").cursor  # type: ignore[arg-type]
