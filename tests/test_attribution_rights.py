# SPDX-License-Identifier: Apache-2.0
"""Whose rights decide on an attribution file in ``excluded``.

Rights on the store decide only while ``excluded`` is the fallback nobody configured, and
only for the files athenaeum writes there. The settings say which it is, never the ignore
file. Synthetic fixtures only.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from athenaeum import access, pii_attribution, storage
from athenaeum.config_core import UnusableConfig
from athenaeum.storage import attribution_files, load_config
from athenaeum.storage.attribution_files import ATTRIBUTION_LEDGERS
from athenaeum.storage.routing import uses_fallback
from tests.test_attribution_private_place import (
    MAPPED,
    OLD_KEY,
    VAULT,
    _granting,
    _key,
    _knowledge,
)

ALL = ["read", "write", "compile", "approve"]


@contextmanager
def _as_a_caller_of_the_store(root: Path) -> Iterator[storage.StorageFacade]:
    with storage.acting_as(access.context.cli()), access.authorizing():
        store = storage.open_facade(load_config(root), root)
        try:
            yield store
        finally:
            storage.close_facade(store)


def _leave(folder: Path, *, marked: bool = True) -> Path:
    if marked:
        attribution_files.mark(folder)
    key = folder / "_attribution" / "_key"
    key.parent.mkdir(parents=True)
    key.write_text(OLD_KEY)
    for name in ATTRIBUTION_LEDGERS:
        (folder / name).write_text("{}\n")
    return key


@pytest.mark.parametrize("settings", [MAPPED, VAULT])
def test_a_leftover_ignore_file_opens_nothing_in_a_chosen_location(
    tmp_path: Path, settings: str
) -> None:
    root = _knowledge(tmp_path, settings + _granting(ALL))
    key = _leave(root / "excluded")
    with _as_a_caller_of_the_store(root):
        for path in (key, *(root / "excluded" / name for name in ATTRIBUTION_LEDGERS)):
            with pytest.raises(storage.AccessDenied):
                storage.read_file(path)


def test_a_users_own_file_keeps_the_rights_of_its_location(tmp_path: Path) -> None:
    root = _knowledge(tmp_path, _granting(ALL))
    _leave(root / "excluded")
    own = root / "excluded" / "_attribution-foo.md"
    own.write_text("private")
    with _as_a_caller_of_the_store(root):
        with pytest.raises(storage.AccessDenied):
            storage.read_file(own)


def test_the_fallback_needs_no_ignore_file(tmp_path: Path) -> None:
    root = _knowledge(tmp_path, _granting(ALL))
    key = _leave(root / "excluded", marked=False)
    with _as_a_caller_of_the_store(root) as store:
        assert storage.read_file(key) == OLD_KEY.encode()
        context = pii_attribution.build_attribution_context(store, load_config(root))
    assert context.value_key_secret.hex() == OLD_KEY


def test_no_answer_is_not_the_fallback(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    assert uses_fallback(None, root) and uses_fallback({}, root)
    assert not uses_fallback(UnusableConfig(load_config(root)), root)
    assert not uses_fallback({"storage": {"mapping": {"pii": "no-such-place"}}}, root)
    (root / "athenaeum.yaml").write_text("storage: [")
    assert not uses_fallback(None, root)
    (root / "athenaeum.yaml").write_text(MAPPED)
    assert not uses_fallback(None, root)


def test_an_excluded_location_in_other_use_is_not_opened(tmp_path: Path) -> None:
    """A compile that has no rights there must not be stopped by looking for old files."""
    main = "wiki-markdown-embedded"
    rights = ", ".join(ALL)
    root = _knowledge(
        tmp_path,
        f"{VAULT}{_granting(ALL)}".replace(
            f"{{main: {{location: {main}}}}}",
            f"{{main: {{location: {main}}}, vault: {{location: vault}}}}",
        ).replace("on: main}]", f"on: main}}, {{to: owner, rights: [{rights}], on: vault}}]"),
    )
    (root / "excluded").mkdir()
    (root / "excluded" / "other.md").write_text("private")
    with _as_a_caller_of_the_store(root) as store:
        context = pii_attribution.build_attribution_context(store, load_config(root))
    assert _key(root / "vault") == context.value_key_secret.hex()
