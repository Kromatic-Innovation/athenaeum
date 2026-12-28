# SPDX-License-Identifier: Apache-2.0
"""The store layout migration framework behind ``athenaeum storage migrate`` (athenaeum#3659).

athenaeum#3227 moves data that older releases kept in a legacy form (a cache-dir
ledger, a config key) into its home in the store. Each move is one *step*,
registered here. This module owns what every step shares: the command's plan and
apply, the layout version stamped in store ``state``, and the check that stops
``athenaeum run`` against a store that still holds a legacy form. It ships no step
of its own, so with nothing registered the run check returns before it opens a store.

Registering a step
------------------

A step is a :class:`MigrateStep`: a unique ``name``, a unique positive integer
``version``, a one-line ``description``, and two callables::

    detect(ctx: MigrateContext) -> Sequence[PendingMove]
    move(ctx: MigrateContext, txn: Transaction, pending: PendingMove) -> None

and optionally ``finish(ctx, pending) -> None``.

* ``detect`` reads the store (``ctx.store``) and anything outside it it needs
  (``ctx.knowledge_root``, ``ctx.cache_dir``, ``ctx.config``) and returns one
  :class:`PendingMove` per *location* that still holds the legacy form: a ledger,
  a directory, a config key, whatever the step moves as one unit. It writes
  nothing. It must not report a location whose data is already at its target, so
  that re-running it after an interrupted apply finds only what is left.
* ``move`` stages that one location's writes on *txn*, a
  :meth:`~athenaeum.storage.facade.StorageFacade.transaction` the framework
  opened for it. The framework commits it, so a location is moved whole or not
  at all. Append-only data is merged with what the target already holds, never
  overwritten. ``move`` must not write outside *txn*. Take each ``expect``
  version from ``store.<namespace>.stat(...)`` (spelled ``.meta(...)`` outside the
  storage package, the same call, so the storage boundary lint passes). The cheaper
  version token a listing reports for an older file works too (athenaeum#3666), but
  ``stat`` is the strongest token and stays the convention.
* ``finish`` runs after the location's transaction committed. It removes a
  source the store transaction cannot reach (a file in the machine-local cache).
  It must be idempotent: if the process dies between the commit and ``finish``,
  the next run's ``detect`` reports the location again, ``move`` must then stage
  nothing that is already at the target, and ``finish`` runs once more.

``version`` orders the steps (lowest first) and is what the stamp records: after
an apply in which every pending step finished, the stamp in store ``state`` holds
the highest registered version. A step whose version is at or below the stamp is
not run again, and nothing reports it: a store stamped by a build that had steps
up to version 3 never runs a step that later arrives as version 2. So a new step
takes a version higher than every version already merged, assigned in merge
order, never in issue order. A production step is a module-level ``STEP`` in the module that
holds it, added to :func:`production_steps` with a literal import there (inside
the function, so importing this module imports no step). A step module takes
:class:`MigrateStep`, :class:`PendingMove` and :class:`MigrateContext` from
:mod:`athenaeum.layout_migrate_step`, never from this module: this module imports
every step, so a step that imported it back would close an import cycle::

    # in athenaeum/<your_step_module>.py
    from athenaeum.layout_migrate_step import MigrateStep, PendingMove
    STEP = MigrateStep(name="raise-ledgers", version=1, description="...",
                       detect=_detect, move=_move, finish=_finish)

    # in production_steps() below
    from athenaeum.<your_step_module> import STEP as raise_ledgers
    return (raise_ledgers,)

:func:`register_step` adds a step at run time and returns a function that
unregisters it again; tests use it.

The run refusal
---------------

:func:`refuse_if_migration_pending` returns :data:`EXIT_MIGRATION_PENDING` (after
printing a message naming ``athenaeum storage migrate``) only when the stamp is
missing or older than the current layout version AND at least one pending step's
detector finds a location. A fresh empty store, and a store with nothing to move,
are never refused, and with no step registered no store is opened.

Layering: L4 routine. Every byte goes through the store facade, obtained for the
knowledge root with :func:`athenaeum.storage.facade_for`; the caller is ambient.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.layout_migrate_step import MigrateContext, MigrateStep, PendingMove

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

#: The ``state`` object that records the store's layout version (``wiki/_storage_layout.json``).
LAYOUT_STAMP_NAME = "_storage_layout.json"

#: ``athenaeum run``'s exit status when the store must be migrated first. The same
#: value as the other refusals made before the run takes its lock (undeclared vault data).
EXIT_MIGRATION_PENDING = 2

#: Exit status for a configuration the command cannot run under (the cache dir inside
#: the knowledge root); the same ``2`` as the other pre-run refusals.
EXIT_CONFIG_ERROR = 2

MIGRATE_COMMAND = "athenaeum storage migrate"


class LayoutStampError(ValueError):
    """The layout stamp in store ``state`` cannot be read."""


_REGISTRY: dict[str, MigrateStep] = {}


def production_steps() -> tuple[MigrateStep, ...]:
    """The steps this release ships. A move step adds a literal import and its ``STEP`` here."""
    from athenaeum.drops_migrate import STEP as drops
    from athenaeum.raise_ledgers_migrate import STEP as raise_ledgers
    from athenaeum.sweep_provenance_redaction_migrate import STEP as sweep_provenance_redaction

    return (raise_ledgers, drops, sweep_provenance_redaction)


def _clash(step: MigrateStep, others: Sequence[MigrateStep]) -> None:
    for other in others:
        if other is not step and (other.name == step.name or other.version == step.version):
            raise ValueError(
                f"migrate step {step.name!r} (version {step.version}) clashes with "
                f"{other.name!r} (version {other.version})"
            )


def register_step(step: MigrateStep) -> Callable[[], None]:
    """Register *step*; return a function that unregisters it.

    Refused (``ValueError``) when another step already has its name or its version.
    """
    _clash(step, [*production_steps(), *_REGISTRY.values()])
    _REGISTRY[step.name] = step

    def remove() -> None:
        if _REGISTRY.get(step.name) is step:
            del _REGISTRY[step.name]

    return remove


def registered_steps() -> tuple[MigrateStep, ...]:
    """Every step, the shipped ones and the registered ones, lowest version first."""
    steps = [*production_steps(), *_REGISTRY.values()]
    for step in steps:
        _clash(step, steps)
    return tuple(sorted(steps, key=lambda s: s.version))


def current_layout_version() -> int:
    """The highest registered step version; ``0`` when no step is registered."""
    return max((s.version for s in registered_steps()), default=0)


def open_context(store: StorageFacade, cache_dir: Path | None = None) -> MigrateContext:
    """The store (a live one, or one opened and kept) and its settings."""
    from athenaeum.config_core import resolve_cache_dir

    root = store.directory()
    config = storage.load_config(root)
    return MigrateContext(
        store=storage.facade_for(root, config),
        knowledge_root=root,
        config=config,
        cache_dir=resolve_cache_dir(cache_dir),
    )


def link_target(folder: Path) -> Path | None:
    """Where *folder* leads when it is itself a link, else ``None``."""
    try:
        probed = storage.local.probe(Path(folder).expanduser())
    except RuntimeError:  # a link loop, which Python before 3.13 raises on
        return None
    return probed.resolved if probed.is_symlink else None


def linked_wiki_message(folder: Path) -> str | None:
    """Why the wiki *folder* is refused when it is a link, else ``None``.

    The refusal ``athenaeum run`` and ``athenaeum drain`` print, and the one
    ``athenaeum doctor`` reports (athenaeum#4341).
    """
    target = link_target(folder)
    if target is None:
        return None
    return (
        f"{folder} is a link to {target}. A linked wiki folder is not accepted: make it a "
        "real folder."
    )


def cache_dir_inside_store_message(knowledge_dir: Path) -> str | None:
    """The one-line error when the cache dir lies inside *knowledge_dir*, else ``None``.

    The machine-local ledgers a step reads live in the cache dir, and the storage
    layer refuses a machine-local kind inside a store (a raw ``LocalRefusal``
    traceback, athenaeum#3680). Both ``athenaeum run`` and ``athenaeum storage
    migrate`` check this first and exit :data:`EXIT_CONFIG_ERROR` with the line.
    The check runs before a store is opened (opening one is what would fail), so it
    takes the knowledge folder, not a store (athenaeum#3919).
    """
    from athenaeum.config_core import resolve_cache_dir
    from athenaeum.storage import local

    root = Path(knowledge_dir)
    cache_dir = resolve_cache_dir()
    try:
        inside = local.is_within(cache_dir, root)
    except local.LocalRefusal:
        inside = True  # not provably outside the store
    if not inside:
        return None
    return (
        f"error: the cache dir {cache_dir} is inside the knowledge root {root}; "
        "the cache dir must be outside the knowledge root "
        "(set ATHENAEUM_CACHE_DIR to a directory elsewhere)."
    )


def read_stamp(store: Any) -> int:
    """The layout version stamped in *store*; ``0`` when there is no stamp."""
    from athenaeum import storage

    try:
        data = store.state.read(LAYOUT_STAMP_NAME)
    except storage.NotFoundError:
        return 0
    try:
        version = json.loads(data)["layout_version"]
    except (ValueError, TypeError, KeyError) as exc:
        raise LayoutStampError(f"the layout stamp {LAYOUT_STAMP_NAME} is unreadable: {exc}")
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        raise LayoutStampError(
            f"the layout stamp {LAYOUT_STAMP_NAME} holds an invalid version {version!r}"
        )
    return version


def _write_stamp(store: Any, version: int) -> None:
    store.state.put(LAYOUT_STAMP_NAME, json.dumps({"layout_version": version}).encode() + b"\n")


@dataclass(frozen=True)
class Plan:
    """What an apply would do: each pending step with the locations it would move."""

    stamped: int
    target: int
    steps: tuple[tuple[MigrateStep, tuple[PendingMove, ...]], ...]

    @property
    def moves(self) -> int:
        return sum(len(found) for _, found in self.steps)

    @property
    def needs_stamp(self) -> bool:
        return self.stamped < self.target


def plan(ctx: MigrateContext) -> Plan:
    """Run each pending step's detector (steps above the stamp); write nothing."""
    stamped = read_stamp(ctx.store)
    found = tuple(
        (step, tuple(step.detect(ctx))) for step in registered_steps() if step.version > stamped
    )
    return Plan(stamped, current_layout_version(), tuple((s, f) for s, f in found if f))


def apply(
    ctx: MigrateContext, on_move: Callable[[MigrateStep, PendingMove], None] | None = None
) -> Plan:
    """Move every pending location, one transaction each, then stamp the layout version.

    Detectors run again step by step, so a step sees what the steps before it left.
    An exception from a mover or a commit propagates with the locations already
    moved committed and the stamp unwritten; the next apply resumes from there.
    Returns the plan that was carried out.
    """
    stamped = read_stamp(ctx.store)
    target = current_layout_version()
    done: list[tuple[MigrateStep, tuple[PendingMove, ...]]] = []
    for step in registered_steps():
        if step.version <= stamped:
            continue
        found = tuple(step.detect(ctx))
        for pending in found:
            txn = ctx.store.transaction()
            step.move(ctx, txn, pending)
            txn.commit()
            if step.finish is not None:
                step.finish(ctx, pending)
            if on_move is not None:
                on_move(step, pending)
        if found:
            done.append((step, found))
    if stamped < target:
        _write_stamp(ctx.store, target)
    return Plan(stamped, target, tuple(done))


def refuse_if_migration_pending(store: StorageFacade) -> int | None:
    """For ``athenaeum run``: print the refusal and return its exit status, or ``None``.

    Returns ``None`` without opening a store when no step is registered, and
    ``None`` when the stamp is current or no pending step finds anything to move.
    Call it before taking the run lock.
    """
    if not registered_steps():
        return None
    root = store.directory()
    misplaced = cache_dir_inside_store_message(root)
    if misplaced is not None:
        print(misplaced, file=sys.stderr)
        return EXIT_CONFIG_ERROR
    ctx = open_context(store)
    try:
        stamped = read_stamp(ctx.store)
    except LayoutStampError as exc:
        print(f"error: {exc}; the run cannot tell whether the store is migrated.", file=sys.stderr)
        return EXIT_MIGRATION_PENDING
    if stamped >= current_layout_version():
        return None
    pending = plan(ctx)
    if not pending.moves:
        return None
    names = ", ".join(step.name for step, _ in pending.steps)
    print(
        f"error: the store at {root} still holds data in a form this release "
        f"no longer reads ({pending.moves} location(s) to move: {names}). Run "
        f"`{MIGRATE_COMMAND}` to see what would move, then `{MIGRATE_COMMAND} --apply`.",
        file=sys.stderr,
    )
    return EXIT_MIGRATION_PENDING
