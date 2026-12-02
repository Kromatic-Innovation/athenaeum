# SPDX-License-Identifier: Apache-2.0
"""The suite's ambient caller is the install's owner (athenaeum#3486).

Every content read goes through a store, and a store's default authorizer refuses a
*request principal* with no vault grant a vault read. A test that does not care who
it is therefore runs as the caller the librarian and the CLI run as in production
(``RequestContext.system("cli")``). A test that checks a refusal must name a
non-owner caller itself, so the refusal is still tested; this module pins both halves.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from athenaeum.request_context import RequestContext, acting_as, current_caller
from athenaeum.storage import AccessDenied
from tests.storage.facade_support import facade
from tests.storage.test_dir_view import SENSITIVE_FILES

TESTS = Path(__file__).parent

#: A test file that asserts the default authorizer's vault refusal.
_ASSERTS_VAULT_REFUSAL = re.compile(
    r"no read grant|(?:read|list|put|delete) refused on location|"
    r"raises\(\s*(?:\w+\.)?AccessDenied"
)

#: What makes the caller (or the authorizer) of such a test explicit: an
#: ``acting_as(...)`` block, a store opened with its own authorizer or vault
#: predicate, or a stub that builds the refusal itself (``AccessDenied(...)``).
_NAMES_ITS_CALLER = re.compile(
    r"acting_as\(|authorizer=|vault_read_allowed=|Authorizer\(|AccessDenied\("
)

_SELF = Path(__file__).name


def test_the_ambient_caller_is_the_owner() -> None:
    caller = current_caller()
    assert caller is not None
    assert caller.system_name == "cli"


def test_a_non_owner_request_principal_is_still_refused_a_vault_read(tmp_path: Path) -> None:
    store = facade(tmp_path, SENSITIVE_FILES)
    vault = tmp_path / "knowledge" / "vault"
    vault.mkdir(parents=True, exist_ok=True)
    page = vault / "ada.md"
    page.write_bytes(b"secret")
    reader = store.content_reader()
    # The owner (the ambient caller) reads it ...
    assert reader.read(page) == b"secret"
    # ... and a request principal with no vault grant does not.
    with acting_as(RequestContext(principal="test", transport="test")):
        with pytest.raises(AccessDenied):
            reader.read(page)
    del store


def test_every_test_asserting_a_vault_refusal_names_its_caller() -> None:
    """A test that expects a refusal must not lean on the ambient caller.

    The ambient caller is the owner, so a refusal asserted without an explicit
    caller or authorizer in the same file would pass for the wrong reason or not at
    all. Grep-based on purpose: the file must say who is asking.
    """
    unnamed = []
    for path in sorted(TESTS.rglob("*.py")):
        if path.name in {_SELF, "conftest.py"}:
            continue
        text = path.read_text(encoding="utf-8")
        if _ASSERTS_VAULT_REFUSAL.search(text) and not _NAMES_ITS_CALLER.search(text):
            unnamed.append(str(path.relative_to(TESTS)))
    assert not unnamed, (
        "these files assert a refusal but name no caller or authorizer; give the test "
        f"an explicit non-owner caller with acting_as(...): {unnamed}"
    )
