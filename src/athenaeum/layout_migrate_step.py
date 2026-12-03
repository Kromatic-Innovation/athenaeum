# SPDX-License-Identifier: Apache-2.0
"""The types a ``storage migrate`` step is built from (athenaeum#3660).

:class:`MigrateStep`, :class:`PendingMove` and :class:`MigrateContext` live here,
in a leaf module, so a step module imports them without importing
:mod:`athenaeum.layout_migrate`. That module imports every shipped step in
:func:`~athenaeum.layout_migrate.production_steps`, so a step that imported it back
would close an import cycle. :mod:`athenaeum.layout_migrate` re-exports all three;
see its docstring for the contract.

Layering: L0 (foundation). Imports nothing from athenaeum.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = ["MigrateContext", "MigrateStep", "PendingMove"]


@dataclass(frozen=True)
class MigrateContext:
    """What a detector and a mover are given."""

    store: Any
    knowledge_root: Path
    config: dict[str, Any] | None
    cache_dir: Path


@dataclass(frozen=True)
class PendingMove:
    """One location a step still has to move.

    ``location`` names the unit the step moves in one transaction and is unique
    within the step; ``summary`` says what would move, for the dry run.
    """

    location: str
    summary: str


@dataclass(frozen=True)
class MigrateStep:
    """One registered move: a detector and a mover (see :mod:`athenaeum.layout_migrate`)."""

    name: str
    version: int
    description: str
    detect: Callable[[MigrateContext], Sequence[PendingMove]]
    move: Callable[[MigrateContext, Any, PendingMove], None]
    finish: Callable[[MigrateContext, PendingMove], None] | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("a migrate step needs a name")
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError(f"migrate step {self.name!r}: version must be a positive int")
