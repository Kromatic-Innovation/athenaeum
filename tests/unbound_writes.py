# SPDX-License-Identifier: Apache-2.0
"""Record directory-view writes that no open store owns (athenaeum#3646).

Every view write resolves its owner in ``DirView._access``
(``athenaeum.storage.wiki_dir``). When no open store owns the addressed entry, the
result carries no facade: the write goes straight to disk, ungated and unscreened.
The unbound-view inventory (``docs/measurements/unbound-view-writes-2026-12-11.md``)
found those writes with a recorder wrapped around that method; this module is the
same recorder as a context manager, so a test can drive one entry point and assert
that none of its writes took the unbound branch. Since the refusal is live, an unbound
write under a store's root raises; :attr:`UnboundWrites.refused` lists those, so a
negative control can assert that the store-less run is refused at one of its rows.

Usage::

    with record_unbound_writes() as writes:
        run_the_entry_point(...)
    assert not writes.from_modules("owner_page.py"), writes.describe()
"""

from __future__ import annotations

import contextlib
import os
import traceback
from collections.abc import Iterator
from dataclasses import dataclass, field

from athenaeum.storage import local, wiki_dir

#: The ``DirView._access`` operations that change what is stored.
WRITE_OPS = frozenset({"put", "delete", "erase"})

_SRC = os.sep + os.path.join("src", "athenaeum") + os.sep


@dataclass(frozen=True)
class UnboundWrite:
    """One write through a view no open store owned."""

    op: str
    name: str
    #: ``(module path under src/athenaeum, function)`` of each production frame,
    #: outermost first, ``storage/wiki_dir.py`` left out.
    stack: tuple[tuple[str, str], ...]

    @property
    def site(self) -> tuple[str, str] | None:
        """The innermost production frame: the write site the inventory names."""
        return self.stack[-1] if self.stack else None


@dataclass
class UnboundWrites:
    """The unbound writes seen inside one :func:`record_unbound_writes` block."""

    writes: list[UnboundWrite] = field(default_factory=list)
    #: The unbound writes the live refusal stopped (athenaeum#3646): under a store's root,
    #: so refused with ``UnboundStoreWrite`` before anything changed.
    refused: list[UnboundWrite] = field(default_factory=list)

    def refused_sites(self) -> set[tuple[str, str] | None]:
        """The write sites of :attr:`refused`."""
        return {w.site for w in self.refused}

    def __bool__(self) -> bool:
        return bool(self.writes)

    def __len__(self) -> int:
        return len(self.writes)

    def from_modules(self, *modules: str) -> list[UnboundWrite]:
        """The writes whose write site is in one of *modules* (``"owner_page.py"``)."""
        wanted = set(modules)
        return [w for w in self.writes if w.site is not None and w.site[0] in wanted]

    def describe(self) -> str:
        """A readable list of the writes, for an assertion message."""
        lines = [f"{len(self.writes)} unbound write(s):"]
        for write in self.writes:
            frames = " > ".join(f"{mod}:{fn}" for mod, fn in write.stack)
            lines.append(f"  {write.op} {write.name!r} via {frames}")
        return "\n".join(lines)


@contextlib.contextmanager
def record_unbound_writes() -> Iterator[UnboundWrites]:
    """Record every write through a view that resolves to no owning facade, and which of
    them the live refusal stopped (:attr:`UnboundWrites.refused`). The refusal itself is
    left exactly as it is: a refused write still raises."""
    seen = UnboundWrites()
    original = wiki_dir.DirView._access
    original_refuse = wiki_dir._refuse_unbound_store_write

    def _stack() -> tuple[tuple[str, str], ...]:
        frames = traceback.extract_stack()[:-2]
        return tuple(
            (frame.filename.split(_SRC, 1)[1], frame.name)
            for frame in frames
            if _SRC in frame.filename and not frame.filename.endswith("storage/wiki_dir.py")
        )

    def _access(self, op, name="", *, directory=False, alive=None):
        result = original(self, op, name, directory=directory, alive=alive)
        if op in WRITE_OPS and result.facade is None:
            seen.writes.append(UnboundWrite(op=op, name=name, stack=_stack()))
        return result

    def _refuse(view, access, name):  # type: ignore[no-untyped-def]
        try:
            original_refuse(view, access, name)
        except local.UnboundStoreWrite:
            seen.refused.append(UnboundWrite(op="put", name=name, stack=_stack()))
            raise

    wiki_dir.DirView._access = _access  # type: ignore[method-assign]
    wiki_dir._refuse_unbound_store_write = _refuse
    try:
        yield seen
    finally:
        wiki_dir.DirView._access = original  # type: ignore[method-assign]
        wiki_dir._refuse_unbound_store_write = original_refuse
