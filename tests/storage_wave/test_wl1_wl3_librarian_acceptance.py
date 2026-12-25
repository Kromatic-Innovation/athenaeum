# SPDX-License-Identifier: Apache-2.0
"""Acceptance test for lane wl1-wl3-librarian (athenaeum#3242).

Part of the storage epic, athenaeum#3221. Red until the lane's modules reach
files, git and processes only through ``athenaeum.storage``. The lane removes
the ``storage_wave`` marker from the tests it makes pass. Helpers:
``tests/storage_wave/support.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.storage_wave.support import (
    Guard,
    assert_lane_clean,
    files_no_git_config,
    memory_config,
)

LANE = "wl1-wl3-librarian"


def test_part_three_remaining_reads_and_state_use_only_the_storage_seam() -> None:
    """athenaeum#3274 scope; also the whole-lane lint for parts one to three."""
    assert_lane_clean(LANE)


def test_part_one_run_gate_needs_no_git_on_plain_files(tmp_path: Path) -> None:
    """athenaeum#3272 scope: sync and the run gate, on ``storage.history: none``."""
    from tests.storage_wave.e2e.pipeline import PHASES

    root = tmp_path / "knowledge"
    root.mkdir()
    guard = Guard(lane=LANE)
    error = PHASES["compile"](root, files_no_git_config(), guard)
    assert not guard.git and not guard.processes and not guard.disk, (
        f"{LANE}: process/disk call(s) outside athenaeum.storage in the run gate: "
        f"{(guard.git + guard.processes + guard.disk)[:3]} (raised: {error})"
    )


def test_part_two_compile_writes_leave_memory_root_absent(tmp_path: Path) -> None:
    """athenaeum#3273 scope: compile writes go through the facade."""
    from tests.storage_wave.e2e.pipeline import PHASES

    token = tmp_path / "knowledge-root-token"
    guard = Guard(lane=LANE)
    error = PHASES["compile"](token, memory_config(), guard)
    assert not token.exists() and not guard.disk, (
        f"{LANE}: token exists={token.exists()}, {len(guard.disk)} disk call(s); "
        f"first: {guard.disk[:3]} (raised: {error})"
    )


# -- the ``librarian`` system caller (operator ruling on athenaeum#3272) -------------


def _read_only_config() -> dict[str, object]:
    return {
        "storage": {
            "history": "none",
            "adapters": {
                "mount": {
                    "backend": "memory",
                    "surface_root": "m",
                    "read_only": True,
                    "corpus_policy": {},
                }
            },
            "mapping": {"shared": "mount"},
        }
    }


def test_librarian_is_an_owner_system_caller_for_vault_reads(tmp_path: Path) -> None:
    """Granted: a vault read. Refused: an unknown name, a server, a write to a read-only mount."""
    from athenaeum.request_context import Caller
    from athenaeum.storage.authz import SYSTEM_CALLERS, DefaultAuthorizer
    from tests.storage.facade_support import VAULT_CONFIG

    assert "librarian" in SYSTEM_CALLERS
    vault = DefaultAuthorizer(VAULT_CONFIG, tmp_path)
    assert vault.check(Caller.system("librarian"), "read", "vault").allowed
    assert vault.check(Caller.system("librarian"), "put", "vault").allowed
    # Controls: the grant is the name, not "any system caller".
    assert not vault.check(Caller.system("serve"), "read", "vault").allowed
    assert not vault.check(Caller.system("librarian2"), "read", "vault").allowed
    assert not vault.check(Caller.system("unattributed"), "read", "vault").allowed
    # Outside the grant: a location the install declared read-only refuses even the librarian.
    mount = DefaultAuthorizer(_read_only_config(), tmp_path)
    assert mount.check(Caller.system("librarian"), "read", "mount").allowed
    assert not mount.check(Caller.system("librarian"), "put", "mount").allowed


def test_librarian_reads_a_vault_page_and_the_audit_row_names_it(tmp_path: Path) -> None:
    from athenaeum.request_context import Caller, acting_as
    from athenaeum.storage import local
    from athenaeum.storage.authz import AccessDenied
    from tests.storage.facade_support import VAULT_CONFIG, facade

    # athenaeum#4171: this asserts a row per read, so ask for rows, not per-run counts.
    store = facade(tmp_path, {**VAULT_CONFIG, "access_ledgers": {"own_reads": "rows"}})
    with acting_as(Caller.system("scheduled")):
        store.pages.put("s.md", b"secret", page_type="secret")
    with acting_as(Caller.system("librarian")):
        assert store.pages.read("s.md", page_type="secret") == b"secret"
    rows = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    assert rows[-1]["principal"] == "system:librarian"
    assert rows[-1]["outcome"] == "granted"
    # The same read as a server outside any request is refused.
    with acting_as(Caller.system("serve")), pytest.raises(AccessDenied):
        store.pages.read("s.md", page_type="secret")
    # A write outside the grant (a read-only location) is refused for the librarian too.
    mount = facade(tmp_path / "ro", _read_only_config())
    with acting_as(Caller.system("librarian")), pytest.raises(AccessDenied, match="read_only"):
        mount.pages.put("p.md", b"x", page_type="shared")


def test_run_acts_as_the_librarian_caller_and_restores_the_ambient_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import librarian
    from athenaeum.request_context import Caller, acting_as, current_caller

    seen: list[str | None] = []

    def probe(ctx: object) -> int:
        caller = current_caller()
        seen.append(None if caller is None else caller.system_name)
        return 1

    monkeypatch.setattr(librarian, "_run_preconditions", probe)
    root = tmp_path / "kb"
    for name in ("raw", "wiki"):
        (root / name).mkdir(parents=True)
    with acting_as(Caller.system("cli")):
        rc = librarian.run(raw_store=root / "raw", wiki_store=root / "wiki", store=root)
        assert current_caller() == Caller.system("cli")
    assert rc == 1
    assert seen == ["librarian"]
