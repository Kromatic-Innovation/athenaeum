# SPDX-License-Identifier: Apache-2.0
"""The default authorizer decides by caller; parity with today's checks (athenaeum#3449)."""

from __future__ import annotations

import contextvars
import threading
from pathlib import Path
from typing import Any

import pytest

from athenaeum.request_context import Caller, RequestContext, acting_as
from athenaeum.storage.authz import AccessDenied, DefaultAuthorizer
from athenaeum.storage.facade import NoCallerError, open_store
from athenaeum.storage.filestore import StoreCapabilityError
from athenaeum.vault_grant import caller_vault_read_check
from tests.storage.facade_support import (  # noqa: F401
    VAULT_CONFIG,
    _store_locations,
    facade,
)

_OPENER = None


@pytest.fixture(autouse=True)
def _real_store_opener(open_test_store):
    """Expose the ``open_test_store`` opener to the module-level helper below."""
    global _OPENER
    _OPENER = open_test_store
    yield
    _OPENER = None


def _real_store(root):
    """A real store over *root* (athenaeum#4121); closed at teardown by the opener."""
    return _OPENER(root)

ALICE = RequestContext(principal=("https://iss.example", "alice"), transport="mcp")
BOB = RequestContext(principal=("https://iss.example", "bob"), transport="mcp")
ANONYMOUS_MCP = RequestContext(principal=None, transport="mcp")

#: A location outside the corpus that is NOT a vault (an archive).
ARCHIVE_CONFIG: dict[str, Any] = {
    "storage": {
        "history": "none",
        "adapters": {
            "archive": {
                "backend": "memory",
                "surface_root": "archive",
                "corpus_policy": {"embedded": False, "recallable": False, "merge_eligible": False},
            }
        },
        "mapping": {"old": "archive"},
    }
}


def _grants(*allowed: RequestContext) -> Any:
    asked: list[tuple[RequestContext, str]] = []

    def check(caller: RequestContext, vault: str) -> bool:
        asked.append((caller, vault))
        return caller in allowed

    check.asked = asked  # type: ignore[attr-defined]
    return check


# -- the caller decides --------------------------------------------------------------


@pytest.mark.parametrize(
    ("caller", "reads_vault"),
    [
        (Caller.system("cli"), True),
        (Caller.system("hook"), True),
        (Caller.system("scheduled"), True),
        (Caller.system("unattributed"), False),
        (Caller.system("serve"), False),
        (Caller.system("mystery"), False),
        (Caller(), False),
    ],
)
def test_vault_read_by_system_caller_without_a_predicate(
    tmp_path: Path, caller: RequestContext, reads_vault: bool
) -> None:
    authz = DefaultAuthorizer(VAULT_CONFIG, tmp_path)
    assert authz.check(caller, "read", "vault").allowed is reads_vault
    assert authz.check(caller, "read", "wiki-markdown-embedded").allowed is (
        caller.system_name != "mystery"
    )


def test_a_request_principal_is_refused_when_no_predicate_was_supplied(tmp_path: Path) -> None:
    authz = DefaultAuthorizer(VAULT_CONFIG, tmp_path)
    assert not authz.check(ALICE, "read", "vault").allowed  # fail closed


def test_system_callers_never_reach_the_predicate_and_requests_always_do(tmp_path: Path) -> None:
    pred = _grants(ALICE)
    authz = DefaultAuthorizer(VAULT_CONFIG, tmp_path, vault_read_allowed=pred)
    for name in ("cli", "hook", "scheduled", "unattributed", "serve"):
        authz.check(Caller.system(name), "read", "vault")
    assert pred.asked == []
    assert authz.check(ALICE, "read", "vault").allowed
    assert not authz.check(BOB, "read", "vault").allowed
    assert not authz.check(ANONYMOUS_MCP, "read", "vault").allowed
    assert pred.asked == [(ALICE, "vault"), (BOB, "vault"), (ANONYMOUS_MCP, "vault")]


def test_a_predicate_cannot_widen_what_a_system_name_means(tmp_path: Path) -> None:
    authz = DefaultAuthorizer(VAULT_CONFIG, tmp_path, vault_read_allowed=lambda c, v: True)
    assert not authz.check(Caller.system("unattributed"), "read", "vault").allowed
    assert not authz.check(Caller.system("serve"), "read", "vault").allowed


def test_one_facade_serves_two_requests_without_sharing_answers(tmp_path: Path) -> None:
    store = facade(tmp_path, VAULT_CONFIG, vault_read_allowed=_grants(ALICE))
    with acting_as(Caller.system("cli")):
        store.pages.put("s.md", b"secret", page_type="secret")
    with acting_as(ALICE):
        assert store.pages.read("s.md", page_type="secret") == b"secret"
    with acting_as(BOB), pytest.raises(AccessDenied):
        store.pages.read("s.md", page_type="secret")
    with acting_as(ALICE):  # a refusal of Bob's did not stick to Alice
        assert store.pages.read("s.md", page_type="secret") == b"secret"


def test_a_call_with_no_caller_is_refused(tmp_path: Path) -> None:
    """athenaeum#3225: no ambient caller refuses every call, the vault and the wiki alike."""
    store = facade(tmp_path, VAULT_CONFIG)
    with acting_as(Caller.system("cli")):
        store.pages.put("s.md", b"secret", page_type="secret")
        store.pages.put("w.md", b"wiki")
    with acting_as(None):
        with pytest.raises(NoCallerError):
            store.pages.read("s.md", page_type="secret")
        with pytest.raises(NoCallerError):
            store.pages.read("w.md")


def test_the_serve_process_caller_reads_no_vault(tmp_path: Path) -> None:
    store = facade(tmp_path, VAULT_CONFIG)
    with acting_as(Caller.system("cli")):
        store.pages.put("s.md", b"secret", page_type="secret")
    with acting_as(Caller.system("serve")), pytest.raises(AccessDenied):
        store.pages.read("s.md", page_type="secret")


def test_a_thread_started_inside_a_call_has_no_caller_and_is_refused(tmp_path: Path) -> None:
    store = facade(tmp_path, VAULT_CONFIG, vault_read_allowed=_grants(ALICE))
    with acting_as(Caller.system("cli")):
        store.pages.put("s.md", b"secret", page_type="secret")
    outcome: dict[str, str] = {}

    def work() -> None:
        try:
            store.pages.read("s.md", page_type="secret")
            outcome["read"] = "allowed"
        except NoCallerError:
            outcome["read"] = "refused"

    with acting_as(ALICE):
        plain = threading.Thread(target=work)
        plain.start()
        plain.join()
        assert outcome["read"] == "refused"  # a plain thread does not inherit the caller
        carried = threading.Thread(target=contextvars.copy_context().run, args=(work,))
        carried.start()
        carried.join()
        assert outcome["read"] == "allowed"  # copy_context().run carries it (documented)


# -- the caller-aware predicate over the grant check ---------------------------


def _two_vault_world(root: Path) -> tuple[dict[str, Any], Path]:
    from tests.test_vault_read_grant import CONFIG, seed_two_vaults

    return CONFIG, seed_two_vaults(root)


def test_the_gate_predicate_answers_per_caller_and_audits_nothing_itself(tmp_path: Path) -> None:
    config, knowledge = _two_vault_world(tmp_path / "knowledge")
    from tests.test_vault_read_grant import ALICE as A
    from tests.test_vault_read_grant import BOB as B

    check = caller_vault_read_check(enforce=True, config=config, store=_real_store(knowledge))
    alice, bob = RequestContext(principal=A), RequestContext(principal=B)
    assert check(alice, "vault_a") and not check(alice, "vault_b")
    assert check(bob, "vault_b") and not check(bob, "vault_a")
    assert not check(RequestContext(), "vault_a")  # no principal holds nothing
    assert not check(RequestContext(principal="alice"), "vault_a")  # a bare string is no identity
    assert not check(alice, "no-such-vault")
    # the predicate writes no audit row of its own: the facade writes the one ledger
    assert not (tmp_path / "audit.jsonl").exists()


def test_an_unenforced_process_allows_every_vault_read_as_today(tmp_path: Path) -> None:
    check = caller_vault_read_check(enforce=False, config=VAULT_CONFIG, store=_real_store(tmp_path))
    assert check(RequestContext(), "vault")


# -- parity: excluded-but-not-sensitive locations stay gated ---------------------------


def test_an_excluded_but_not_sensitive_location_is_gated_like_surface_read_permitted(
    tmp_path: Path,
) -> None:
    """Pinned (athenaeum#3449, consistent with athenaeum#3161's last criterion).

    athenaeum#3161 says an existing outside-the-corpus location that is not marked
    sensitive keeps today's read behaviour, and today ``surface_read_permitted``
    gates every location outside the corpus. So the facade gates it too.
    """
    from athenaeum.storage.routing import available_adapters

    adapter = available_adapters(ARCHIVE_CONFIG)["archive"]
    assert not adapter.sensitive and not adapter.corpus_policy.in_corpus
    store = facade(tmp_path, ARCHIVE_CONFIG, vault_read_allowed=_grants(ALICE))
    with acting_as(Caller.system("cli")):
        store.pages.put("a.md", b"old", page_type="old")
        assert store.pages.read("a.md", page_type="old") == b"old"
    with acting_as(Caller.system("unattributed")), pytest.raises(AccessDenied):
        store.pages.read("a.md", page_type="old")
    with acting_as(BOB), pytest.raises(AccessDenied):
        store.pages.read("a.md", page_type="old")
    with acting_as(ALICE):
        assert store.pages.read("a.md", page_type="old") == b"old"


def test_a_location_in_the_corpus_is_never_gated_by_the_vault_predicate(tmp_path: Path) -> None:
    pred = _grants()
    store = facade(tmp_path, ARCHIVE_CONFIG, vault_read_allowed=pred)
    with acting_as(BOB):
        store.pages.put("w.md", b"wiki")
        assert store.pages.read("w.md") == b"wiki"
    assert pred.asked == []


# -- parity: delete and move refuse as the legacy store does -----------------------------


def _unrecoverable_config(**adapter: Any) -> dict[str, Any]:
    return {
        "storage": {
            "history": "git",
            "adapters": {
                "scratch": {
                    "backend": "memory",
                    "surface_root": "scratch",
                    "corpus_policy": {},
                    **adapter,
                }
            },
            "mapping": {"scratch": "scratch"},
        }
    }


def test_delete_and_move_refuse_a_location_neither_versioned_nor_purgeable(tmp_path: Path) -> None:
    store = facade(tmp_path, _unrecoverable_config(purgeable=False))
    with acting_as(Caller.system("cli")):
        store.pages.put("a.md", b"x", page_type="scratch")
        with pytest.raises(StoreCapabilityError, match="neither versioned"):
            store.pages.delete("a.md", page_type="scratch")
        with pytest.raises(StoreCapabilityError, match="neither versioned"):
            store.move(
                store.pages.ref("a.md", page_type="scratch"),
                store.pages.ref("b.md", page_type="scratch"),
            )
        assert store.pages.read("a.md", page_type="scratch") == b"x"  # nothing was removed


def test_delete_and_move_are_allowed_where_the_legacy_store_allows_them(tmp_path: Path) -> None:
    for name, config in (
        ("purgeable", _unrecoverable_config()),
        (
            "history_none",
            {
                **_unrecoverable_config(purgeable=False),
                "storage": {**_unrecoverable_config(purgeable=False)["storage"], "history": "none"},
            },
        ),
    ):
        store = facade(tmp_path / name, config)
        with acting_as(Caller.system("cli")):
            store.pages.put("a.md", b"x", page_type="scratch")
            store.move(
                store.pages.ref("a.md", page_type="scratch"),
                store.pages.ref("b.md", page_type="scratch"),
            )
            assert store.pages.delete("b.md", page_type="scratch") is True


def test_a_versioned_location_may_be_deleted_from_even_when_not_purgeable(tmp_path: Path) -> None:
    config = {
        "storage": {
            "history": "git",
            "adapters": {
                "keep": {
                    "backing_store": "markdown",
                    "surface_root": "keep",
                    "purgeable": False,
                    "corpus_policy": {},
                }
            },
            "mapping": {"keep": "keep"},
        }
    }
    store = facade(tmp_path, config)
    with acting_as(Caller.system("cli")):
        store.pages.put("a.md", b"x", page_type="keep")
        assert store.pages.delete("a.md", page_type="keep") is True


def test_the_destructive_refusal_comes_after_the_authorizer(tmp_path: Path) -> None:
    store = open_store(
        _unrecoverable_config(purgeable=False),
        tmp_path / "knowledge",
        create=True,
        cache_dir=tmp_path / "cache",
    )
    with acting_as(Caller.system("cli")):
        store.pages.put("a.md", b"x", page_type="scratch")
    with acting_as(Caller.system("mystery")), pytest.raises(AccessDenied):
        store.pages.delete("a.md", page_type="scratch")


def _keep_config() -> dict[str, Any]:
    return {
        "storage": {
            "history": "git",
            "adapters": {
                "keep": {
                    "backing_store": "markdown",
                    "surface_root": "keep",
                    "purgeable": False,
                    "corpus_policy": {},
                }
            },
            "mapping": {"keep": "keep"},
        }
    }


def _open_without_create(root: Path, cache: Path) -> Any:
    (root / "keep").mkdir(parents=True)
    return open_store(_keep_config(), root, create=False, cache_dir=cache)


def test_a_surface_inside_the_knowledge_repo_counts_as_versioned(tmp_path: Path) -> None:
    """The legacy rule: a surface under the knowledge root's own repo is versioned,
    even though it has no ``.git`` of its own (and so uses the files backend)."""
    import subprocess

    root = tmp_path / "knowledge"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    store = _open_without_create(root, tmp_path / "cache")
    with acting_as(Caller.system("cli")):
        store.pages.put("a.md", b"x", page_type="keep")
        assert store.pages.delete("a.md", page_type="keep") is True


def test_a_repo_above_an_unversioned_knowledge_root_does_not_count(tmp_path: Path) -> None:
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    store = _open_without_create(tmp_path / "knowledge", tmp_path / "cache")
    with acting_as(Caller.system("cli")):
        store.pages.put("a.md", b"x", page_type="keep")
        with pytest.raises(StoreCapabilityError, match="neither versioned"):
            store.pages.delete("a.md", page_type="keep")


@pytest.mark.parametrize(
    ("principal", "transport"),
    [
        ("system:cli", "mcp"),
        ("system:hook", "http"),
        ("system:scheduled", "mcp"),
        ("system:cli", None),
    ],
)
def test_a_system_principal_string_on_a_request_is_not_a_system_caller(
    tmp_path: Path, principal: str, transport: str | None
) -> None:
    pred = _grants()
    authz = DefaultAuthorizer(VAULT_CONFIG, tmp_path, vault_read_allowed=pred)
    spoof = RequestContext(principal=principal, transport=transport)
    assert not authz.check(spoof, "read", "vault").allowed
    assert pred.asked == [(spoof, "vault")]  # an ordinary principal: the predicate decides
    assert not DefaultAuthorizer(VAULT_CONFIG, tmp_path).check(spoof, "read", "vault").allowed
