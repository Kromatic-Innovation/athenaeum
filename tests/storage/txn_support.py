# SPDX-License-Identifier: Apache-2.0
"""Shared builders for the transaction and lease tests (athenaeum#3238)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from athenaeum.storage import lease as lease_mod
from athenaeum.storage import txn
from athenaeum.storage.backend import Backend, Key, list_all
from athenaeum.storage.backends.files import SURFACE_LAYOUT, FilesBackend, NamespaceLayout
from athenaeum.storage.backends.memory import MemoryBackend

KINDS = ("memory", "files")
HOME = "home"
VAULT = "vault"


class SimulatedCrash(Exception):
    """Raised from a step hook to stand in for the process dying at that point."""


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


@pytest.fixture(autouse=True)
def _clean_lease_table() -> Iterator[None]:
    lease_mod._TABLE.clear()
    yield
    lease_mod._TABLE.clear()


@dataclass
class Env:
    kind: str
    home: Backend
    vault: Backend
    clock: FakeClock = field(default_factory=FakeClock)
    scope: str = "env"

    @property
    def backends(self) -> dict[str, Backend]:
        return {HOME: self.home, VAULT: self.vault}

    def resolve(self, location: str, op: str = "put") -> Backend | None:
        return self.backends.get(location)

    def take(
        self,
        name: str = "run",
        *,
        holder: str | None = None,
        scope: str | None = None,
        ttl: float = 60.0,
        hook: txn.StepHook | None = None,
    ) -> lease_mod.LeaseHandle:
        """Acquire a lease; a fresh acquisition replays orphaned journals."""

        def recover(handle: lease_mod.LeaseHandle) -> None:
            txn.recover(self.home, self.resolve, handle, on_step=hook)

        return lease_mod.acquire(
            self.home,
            name,
            scope=scope or self.scope,
            ttl=ttl,
            clock=self.clock,
            recover=recover,
            holder=holder,
            renew=False,
        )

    def transaction(
        self, handle: lease_mod.LeaseHandle | None, on_step: txn.StepHook | None = None
    ) -> txn.Transaction:
        return txn.Transaction(
            home=HOME,
            backends=self.backends,
            acquire_lease=lambda: handle or self.take(),
            lease=handle,
            on_step=on_step,
        )

    def pages(self) -> dict[str, bytes]:
        return {m.key.name: self.home.read(m.key) for m in list_all(self.home, "pages", "")}

    def journals(self) -> list[str]:
        return [m.key.name for m in list_all(self.home, "journal", txn.JOURNAL_PREFIX)]

    def vault_names(self) -> set[str]:
        return {m.key.name for m in list_all(self.vault, "pages", "records/")}


def make_env(kind: str, tmp_path: Path) -> Env:
    if kind == "memory":
        return Env(kind, MemoryBackend(), MemoryBackend(), scope=str(tmp_path))
    home_root, vault_root = tmp_path / "home", tmp_path / "vault"
    home_root.mkdir()
    vault_root.mkdir()
    home = FilesBackend(home_root, lease_mod.with_journal({"pages": NamespaceLayout("pages")}))
    return Env(kind, home, FilesBackend(vault_root, SURFACE_LAYOUT), scope=str(tmp_path))


def ref_body(content_hash: str) -> bytes:
    return f"ref:{content_hash}\n".encode()


def referenced(page: bytes) -> str:
    return page.decode().split("\n", 1)[0].removeprefix("ref:")


def vault_key(page_type: str, uid: str, data: bytes) -> Key:
    return Key("pages", txn.vault_name(page_type, uid, data))


def seed(env: Env) -> dict[str, str]:
    """Pages ``a`` (to be updated) and ``c`` (to be deleted), each with a vault version."""
    versions: dict[str, str] = {}
    for uid in ("a", "c"):
        data = f"secret-{uid}0".encode()
        env.vault.put(vault_key("note", uid, data), data, expect=None)
        env.home.put(Key("pages", f"{uid}.md"), ref_body(txn.content_hash(data)), expect=None)
        meta = env.home.stat(Key("pages", f"{uid}.md"))
        assert meta is not None
        versions[uid] = meta.version
    return versions


C_VAULT = b"secret-c0"


def stage(t: txn.Transaction, versions: dict[str, str]) -> None:
    """Update ``a``, create ``b``, delete ``c`` and its vault version, added out of order."""
    t.delete(
        HOME,
        Key("pages", "c.md"),
        expect=versions["c"],
        vault_versions=[(VAULT, vault_key("note", "c", C_VAULT))],
    )
    h2 = t.put_vault(VAULT, "note", "b", b"secret-b")
    t.put(HOME, Key("pages", "b.md"), ref_body(h2), expect=None)
    h1 = t.put_vault(VAULT, "note", "a", b"secret-a1")
    t.put(HOME, Key("pages", "a.md"), ref_body(h1), expect=versions["a"])


STEP_COUNT = 6
LABELS = ["journaled"] + [f"step:{i}" for i in range(STEP_COUNT)]


def crash_at(label: str) -> Callable[[str], None]:
    def hook(seen: str) -> None:
        if seen == label:
            raise SimulatedCrash(label)

    return hook


def assert_consistent(env: Env) -> None:
    """No page references a vault version that is missing; a live page keeps its versions."""
    names = env.vault_names()
    for name, body in env.pages().items():
        wanted = referenced(body)
        assert any(n.endswith("/" + wanted) for n in names), f"{name} references missing {wanted}"


def assert_complete(env: Env) -> None:
    pages = env.pages()
    assert sorted(pages) == ["a.md", "b.md"]
    assert referenced(pages["a.md"]) == txn.content_hash(b"secret-a1")
    assert referenced(pages["b.md"]) == txn.content_hash(b"secret-b")
    assert txn.vault_name("note", "c", C_VAULT) not in env.vault_names()
    assert env.journals() == []
    assert_consistent(env)


def extract_hash(body: bytes) -> list[str]:
    """What a test page references: the hash after ``ref:`` on its first line."""
    return [referenced(body)] if body.startswith(b"ref:") else []


def sweep_orphans(env: Env) -> list[str]:
    """Sweep the vault under the run lease, far past the grace period."""
    import time

    handle = env.take()
    try:
        return txn.sweep(
            env.vault,
            VAULT,
            handle,
            page_sources={HOME: env.home, VAULT: env.vault},
            extract=extract_hash,
            home=env.home,
            now=time.time() + txn.GRACE_SECONDS + 10,
        )
    finally:
        handle.release()


def settle(env: Env) -> None:
    """After recovery the only thing that may be left is an orphaned vault version of the
    deleted page (recovery never deletes a vault version on a parent it did not itself
    delete); the sweep removes it, and then the outcome is complete."""
    assert_consistent(env)
    sweep_orphans(env)
    assert_complete(env)
