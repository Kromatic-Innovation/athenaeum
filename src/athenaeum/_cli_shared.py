# SPDX-License-Identifier: Apache-2.0
"""Shared CLI/argparse helpers for ``cli.py`` and the ``_cmd_*`` subcommands.

Contract: the small argparse-type functions (``_positive_int``, ``_iso_date``),
the run-lock flag group, the lock-acquire helper, and the lock-contention exit
code that BOTH ``cli.py`` AND the per-subcommand ``_cmd_*.py`` modules need. Extracted
here (issue athenaeum#545) so a ``_cmd_*`` module can reuse them WITHOUT importing
``cli.py`` — the ``cli`` <-> ``_cmd_drain`` back-edge that formed a 2-node import
cycle. ``_cmd_drain`` was the only ``_cmd_*`` module reaching back into ``cli``
(``_add_lock_args``/``_positive_int``/``_acquire_or_exit``); the other
``_cmd_*`` modules import nothing from ``cli`` and are the shape this move
restores ``_cmd_drain`` to.

Layering: L5 presentation-support leaf. Imports only stdlib plus
the settings modules, :mod:`athenaeum.layout_migrate` and
:mod:`athenaeum.storage.runlock` (all lower, none imports ``cli`` or any
``_cmd_*`` module back). ``cli.py`` re-exports these names, so its own internal
call sites (``_add_lock_args(run_parser)`` etc.) keep working unchanged.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import sys
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT, UnusableConfig, resolve_cache_dir
from athenaeum.layout_migrate import link_target, linked_wiki_message
from athenaeum.storage import local, page_changes

#: Where a help string points a reader for a document that is not in the
#: wheel (athenaeum#3393): the docs tree on the released branch.
DOCS_URL = "https://github.com/Kromatic-Innovation/athenaeum/blob/main/docs/"

if TYPE_CHECKING:
    from athenaeum.storage import RunLock


def _no_history_declared(store: storage.StorageFacade, command: str) -> bool:
    """True (after printing "no history") when ``storage.history`` is ``none`` (athenaeum#3164).

    A command that reads history to restore a snapshot has nothing to read under
    a declared ``none``: it reports that and the caller exits 0.
    """
    from athenaeum.config_core import StorageConfigError
    from athenaeum.storage import load_config
    from athenaeum.storage_settings import resolve_storage_history

    knowledge_dir = store.directory()
    try:
        declared = resolve_storage_history(load_config(knowledge_dir))
    except StorageConfigError:
        return False
    if declared != "none":
        return False
    print(f"no history: storage.history is none, so `{command}` has no snapshot to restore.")
    return True


def _refuse_unusable_config(config: dict[str, Any], *, as_json: bool = False) -> int | None:
    """The exit code for a command that would do nothing, or act on the defaults, because
    ``athenaeum.yaml`` cannot be used; ``None`` when the settings are good.

    One line on stderr; with *as_json*, stdout gets one JSON object too.
    """
    if not isinstance(config, UnusableConfig):
        return None
    message = f"{config.reason}; nothing was done."
    if as_json:
        print(json.dumps({"ok": False, "error": message}))
    print(f"error: {message}", file=sys.stderr)
    return 1


def _resolve_knowledge_root(args: argparse.Namespace, attr: str = "path") -> Path:
    """Resolve the knowledge root off ``args`` (issue athenaeum#1349, athenaeum#2445).

    Shared by every ``_cmd_*`` subcommand that accepts a knowledge-root flag:
    falls back to :data:`athenaeum.config_core.DEFAULT_KNOWLEDGE_ROOT` when ``args``
    carries no ``attr`` attribute or it is ``None``, then expands a ``~``
    prefix and resolves to an absolute path. Formerly re-derived independently
    in nine modules (seven ``_resolve_wiki_root`` copies plus two of this
    function's own name); collapsed here so ``.expanduser().resolve()`` is
    applied in exactly one place.

    ``attr`` defaults to ``"path"`` (the ``--path`` flag most subcommands
    expose). A handful of subcommands instead expose the same concept as
    ``--knowledge-root`` / ``args.knowledge_root``; pass ``attr="knowledge_root"``
    for those so the identical ``.expanduser().resolve()`` behaviour applies
    without a second copy of this function (issue athenaeum#2445).
    """
    chosen = (getattr(args, attr, None) or DEFAULT_KNOWLEDGE_ROOT).expanduser()
    return local.probe(chosen).resolved


def _refuse_external_wiki_root(
    command: str,
    wiki_arg: Path | None,
    store_arg: Path | None,
    *,
    requires_store: bool = False,
) -> int | None:
    """Exit code 1 (after printing why) when an explicit ``--wiki-root`` is outside the store.

    One store owns one wiki (athenaeum#3646): a ``--wiki-root`` outside the
    knowledge root would have the command write pages to a wiki no open store
    owns. Returns ``None`` when the check passes. Only an explicit
    ``--wiki-root`` is checked: a defaulted wiki derives from the knowledge
    root and is inside it by construction. Both paths are expanded (``~``) and
    resolved, and containment is decided by :func:`athenaeum.storage.local.is_within`
    (file identity, not string prefixes); a path it cannot resolve is refused.
    Call it right after the paths are resolved, before any lock, config read or
    write. With *requires_store*, a ``--wiki-root`` given without a knowledge root is
    refused too (``repair``, ``dedupe persons``: athenaeum#3646).
    """
    if wiki_arg is not None and store_arg is None and requires_store:
        # *requires_store*: the command would otherwise treat ``<wiki-root>/..`` as the
        # store and write its marker there, which can be any shared directory.
        print(
            f"error: `{command}` --wiki-root needs --knowledge-root: one store owns one wiki, "
            "so name the knowledge root the wiki lives in (or omit --wiki-root to use "
            "<knowledge-root>/wiki).",
            file=sys.stderr,
        )
        return 1
    if wiki_arg is None or store_arg is None:
        return None
    advice = (
        "One store owns one wiki: pass a --wiki-root inside the knowledge root, or omit "
        "it to use <knowledge-root>/wiki."
    )
    target = link_target(wiki_arg)
    if target is not None:
        advice = f"{wiki_arg} is a link to {target}. {advice}"
    return _refuse_outside_store(command, "--wiki-root", wiki_arg, store_arg, advice)


def absolute_knowledge_root(args: argparse.Namespace) -> None:
    """Make the knowledge root on *args* absolute, once for every command (athenaeum#4277).

    A store knows its locations by absolute path, so a root given relative to the
    working folder (or with ``~``) is expanded before any command sees it. Symlinks are
    left as written, as for an absolute root.
    """
    for attr in ("knowledge_root", "path"):
        given = getattr(args, attr, None)
        if isinstance(given, Path):
            setattr(args, attr, given.expanduser().absolute())


#: A store has one of these. Not ``.athenaeum/``: older versions made that in any folder.
_PARTS_OF_A_STORE = ("wiki", "raw", "athenaeum.yaml")

#: Commands that say something true without a store: they make one, look for it themselves,
#: work on this machine's own files, or take only settings from it.
NO_STORE_NEEDED = frozenset(
    {
        "access log",
        "demo",
        "dimensions",
        "doctor",
        "explain-routing",
        "init",
        "measure shadow-parity",
        "push-metrics",
        "query-topics",
        "quiesce",
        "recovery-yield",
        "schedule",
        "serve",
        "spend",
        "status",
    }
)


#: Commands that refuse such a folder themselves, with the exit codes and messages they
#: document, or that first look whether they are switched off.
REFUSES_ITSELF = frozenset(
    {
        "authority lint",
        "claims",
        "ingest",
        "intake check",
        "pii-restore",
        "recall",
        "recompile",
        "reindex",
        "repair",
        "run",
        "session-end",
        "subject-population",
        "surface-divergence",
    }
)


def no_store_there(args: argparse.Namespace) -> bool:
    """Whether the folder a command was given is no store, after printing why (athenaeum#4566).

    Asked once, before any command: one that reads a folder with nothing in it finds nothing
    wrong there, and one that writes makes a store of it.
    """
    from athenaeum.killswitch import is_disabled

    name = command_name(args)
    names = {name, name.split(" ")[0]} | ({f"{name} --apply"} if _applies(args) else set())
    if names & (NO_STORE_NEEDED | REFUSES_ITSELF):
        return False
    if names & _SWITCHED_OFF_WITH_COMPILE and is_disabled("compile"):
        return False  # the command says that, and does nothing
    asked = [getattr(args, attr) for attr in ("path", "knowledge_root") if hasattr(args, attr)]
    if not asked or (not any(asked) and getattr(args, "wiki_root", None) is not None):
        return False
    given = (next(filter(None, asked), None) or DEFAULT_KNOWLEDGE_ROOT).expanduser()
    if any(local.probe(given / part).exists for part in _PARTS_OF_A_STORE):
        return False
    missing = not local.probe(given).exists
    around = next((p for p in given.parents if _is_whole_store(p)), None)
    advice = "Give the folder of your store with --path."
    if around is not None:
        advice = f"It is in the store {around}: give that with --path."
    elif missing:  # one that is there may have a store in it
        advice += f" To make a new one there, run 'athenaeum init --path {given}'."
    print(
        f"Knowledge directory not found: {given}"
        if missing
        else f"Not a knowledge directory: {given} (it has none of {', '.join(_PARTS_OF_A_STORE)})",
        advice,
        sep="\n",
        file=sys.stderr,
    )
    return True


def _applies(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "apply", False))


def _is_whole_store(folder: Path) -> bool:
    """Whether *folder* has pages and something else a store has: any folder may have a ``wiki``."""
    there = [part for part in _PARTS_OF_A_STORE if local.probe(folder / part).exists]
    return "wiki" in there and len(there) > 1


def linked_wiki_refused(command: str, folder: Path) -> bool:
    """Whether the wiki *folder* a command would compile into is a link, after printing why.

    For the default ``wiki/``, which no ``--wiki-root`` names: it is refused up front, as
    a linked ``--wiki-root`` is, because the files backend would refuse it part way through.
    """
    reason = linked_wiki_message(folder)
    if reason is None:
        return False
    print(f"error: `{command}`: {reason}", file=sys.stderr)
    return True


def compile_wiki_location(command: str, store: storage.StorageFacade, folder: Path) -> str | None:
    """:func:`wiki_root_location` for a command that compiles into the folder.

    A run reads the schema and names pages from the wiki's parent folder, so it also
    refuses a surface that is not directly under the knowledge root.
    """
    location = wiki_root_location(command, store, folder)
    if location in (None, storage.DEFAULT_ADAPTER_NAME):
        return location
    beside = local.probe(Path(folder).expanduser()).resolved.parent / "wiki"
    try:
        storage.location_of(store, beside, "wiki")
    except TypeError:
        print(
            f"error: `{command}` --wiki-root {folder} is not directly under the knowledge "
            "root, so nothing can be compiled into it.",
            file=sys.stderr,
        )
        return None
    return location


def wiki_root_location(command: str, store: storage.StorageFacade, folder: Path) -> str | None:
    """The location of *store* that a ``--wiki-root`` *folder* names, or ``None``.

    A command accepts the store's ``wiki/`` folder or the root of one of its surfaces
    (athenaeum#3919). Any other folder prints why and gives ``None``. Call it right after
    the store opens, before any work.
    """
    linked = linked_wiki_message(folder)
    try:
        location = storage.location_of(store, Path(folder).expanduser(), "wiki")
    except TypeError as exc:
        why = linked or str(exc)
    else:
        # The store's own wiki/ is never reached through a link: the files backend
        # refuses one part way through a command.
        if linked is None or location != storage.DEFAULT_ADAPTER_NAME:
            return location
        why = linked
    print(f"error: `{command}` --wiki-root: {why}", file=sys.stderr)
    return None


class RawRootOutsideStore(ValueError):
    """A raw intake folder named outside ``<knowledge-root>/raw`` (athenaeum#3919)."""


def raw_root_refusal(source: str, raw_arg: Path, store_arg: Path) -> str | None:
    """Why *raw_arg* cannot be the raw intake of the store at *store_arg*, or ``None``.

    The raw intake of a store is part of it (athenaeum#3919, operator rulings of
    2026-12-15), as its wiki is (:func:`_refuse_external_wiki_root`, athenaeum#3646):
    a raw folder must be ``<knowledge-root>/raw`` or a folder inside it. The wiki, the
    knowledge root itself and anything else in the store outside ``raw/`` are refused,
    as is anything outside the store (a symlink out of ``raw/`` included). *source*
    names what gave the folder: ``"`run` --raw-root"`` or
    ``"`serve` KNOWLEDGE_RAW_PATH"``. Both paths are expanded (``~``) and resolved,
    and containment is decided by :func:`athenaeum.storage.local.is_within` (file
    identity, not string prefixes); a path that cannot be resolved is refused.

    A folder kept elsewhere can still be read as intake: link it under
    ``<knowledge-root>/raw`` and list it in ``storage.intake_roots``
    (:mod:`athenaeum.storage.intake_roots`; such a folder is read, never written).
    """
    given = Path(raw_arg).expanduser()
    root = Path(store_arg).expanduser()
    try:
        given = local.probe(given).resolved
        root = local.probe(root).resolved
        inside = local.is_within(given, root / "raw")
        reason = ""
    except (OSError, RuntimeError, local.LocalRefusal) as exc:
        inside = False
        reason = f" ({exc})"
    if inside:
        return None
    return (
        f"{source} {given} is not the raw folder {root / 'raw'} of the knowledge root "
        f"{root} or a folder inside it{reason}. A store owns its raw intake: pass "
        "<knowledge-root>/raw or a folder inside it, or leave it unset to use "
        "<knowledge-root>/raw."
    )


def checked_raw_root(source: str, raw_arg: Path, store_arg: Path) -> Path:
    """*raw_arg*, or :class:`RawRootOutsideStore` with :func:`raw_root_refusal`'s message."""
    refusal = raw_root_refusal(source, raw_arg, store_arg)
    if refusal is not None:
        raise RawRootOutsideStore(refusal)
    return raw_arg


def _refuse_external_raw_root(command: str, raw_arg: Path | None, store_arg: Path) -> int | None:
    """Exit code 1 (after printing why) when an explicit ``--raw-root`` is refused.

    The rule is :func:`raw_root_refusal`'s. Returns ``None`` when the check passes or
    no ``--raw-root`` was given. Call it right after the paths are resolved, before
    any lock, config read or write.
    """
    if raw_arg is None:
        return None
    refusal = raw_root_refusal(f"`{command}` --raw-root", raw_arg, store_arg)
    if refusal is None:
        # athenaeum#3919: a folder inside raw/ limits the command, so a mistyped one
        # must stop it rather than run it over nothing.
        given = Path(raw_arg).expanduser()
        below = local.subfolder_of(given, Path(store_arg).expanduser() / "raw")
        if below is None or local.probe(given).is_dir:
            return None
        refusal = f"`{command}` --raw-root {given} is not an existing, readable folder."
    print(f"error: {refusal}", file=sys.stderr)
    return 1


def _refuse_outside_store(
    command: str, flag: str, arg: Path, store_arg: Path, advice: str
) -> int | None:
    """Exit code 1 (after printing why) when *arg* does not resolve inside *store_arg*.

    Both paths are expanded (``~``) and resolved, and containment is decided by
    :func:`athenaeum.storage.local.is_within` (file identity, not string prefixes); a
    path it cannot resolve is refused.
    """
    given = Path(arg).expanduser()
    root = Path(store_arg).expanduser()
    try:
        given = local.probe(given).resolved
        root = local.probe(root).resolved
        inside = local.is_within(given, root)
        reason = ""
    except (OSError, RuntimeError, local.LocalRefusal) as exc:
        inside = False
        reason = f" ({exc})"
    if inside:
        return None
    print(
        f"error: `{command}` {flag} {given} is outside the knowledge root {root}{reason}. {advice}",
        file=sys.stderr,
    )
    return 1


def _resolve_wiki_root(args: argparse.Namespace) -> Path:
    """Resolve the wiki root under the knowledge root (issue athenaeum#1349).

    Built on top of :func:`_resolve_knowledge_root` rather than re-deriving
    it, so the ``.expanduser().resolve()`` call stays written in one place.
    """
    return _resolve_knowledge_root(args) / "wiki"


def _iso_date(value: str) -> date:
    """Argparse type for an ISO-8601 ``YYYY-MM-DD`` ``--as-of`` date (issue athenaeum#308).

    Unlike the fail-open frontmatter date parse, an operator explicitly
    requesting an as-of view with a malformed date gets a loud parse error
    rather than a silent today-view.
    """
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid ISO date (expected YYYY-MM-DD): {value!r}"
        ) from None


def _positive_int(value: str) -> int:
    """Argparse type for flags that must be a strictly positive integer.

    Issue athenaeum#220: a zero or negative ``--max-api-calls`` would defer the
    entire intake while exiting 0 — reject it at parse time instead.
    """
    try:
        ivalue = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid positive int value: {value!r}") from None
    if ivalue <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer (got {value!r})")
    return ivalue


#: Exit code returned when a mutating command cannot acquire the run lock
#: (issue athenaeum#309). Non-zero so cron / alerting sees the contention; distinct
#: from the generic error (1) and dry-run-found (2) codes some commands use.
#:
#: Shares its value (75) with the UNRELATED
#: :data:`~athenaeum.librarian.EXIT_GRACEFUL_PARTIAL`
#: (`src/athenaeum/librarian.py`) — an internal wall-clock-deadline code.
#: The two are not interchangeable: this code fires before any pipeline
#: work starts, so nothing is committed and nothing is deferred to disk,
#: unlike EXIT_GRACEFUL_PARTIAL's "partial progress, resumable" case. See
#: docs/reference/exit-codes.md ("`75` also collides with `EXIT_LOCK_HELD`", issue
#: athenaeum#1379); renumbering either constant is a separate, open decision
#: not made there.
EXIT_LOCK_HELD = 75

#: Exit code for "the requested uid/resource does not exist" (issue athenaeum#1270).
#: This is the existing generic-error code (1), named here so a caller can key
#: off the constant instead of the bare literal, and so it reads as a
#: deliberate, stable contract rather than argparse's incidental default.
#: MUST stay distinct from :data:`EXIT_INTERNAL_ERROR` below — see that
#: constant's docstring for why the distinction is load-bearing.
EXIT_NOT_FOUND = 1

#: Exit code for "the lookup succeeded but something else inside the command
#: failed" (issue athenaeum#1270) — e.g. a page whose frontmatter holds a
#: value the JSON encoder chokes on. Before this constant existed, an
#: uncaught exception fell through to Python's default uncaught-exception
#: exit status, which is ALSO 1 — identical to :data:`EXIT_NOT_FOUND`. That
#: collapse is the defect: a caller keying off the exit code (e.g.
#: a downstream contact-sync script's ``read_person()``, which maps every nonzero exit
#: that isn't argparse's "invalid choice" to "unknown uid") could not tell an
#: existing-but-broken record from a genuinely absent one. 70 is BSD
#: sysexits.h's ``EX_SOFTWARE`` ("an internal software error"); chosen over an
#: adjacent small integer so it reads as intentional, not incremented.
EXIT_INTERNAL_ERROR = 70

#: Exit code when a PII-scanning command finds something to act on (issue
#: athenaeum#2445). A "found something" signal distinct from the generic
#: error code 1, shared by ``athenaeum outbound-lint`` (``_cmd_outbound.py``)
#: and ``athenaeum storage lint-pii`` (``_cmd_storage.py``) — both previously
#: defined this constant locally with the same value (2); collapsed here so
#: a caller keying off the exit code sees one definition, not two that could
#: drift apart.
EXIT_PII_FOUND = 2


def _add_lock_args(
    parser: argparse.ArgumentParser, *, default_wait_help: str | None = None
) -> None:
    """Add the shared run-lock ``--wait`` / ``--force`` flags (issue athenaeum#309).

    Mutating commands acquire an exclusive lock on
    ``<knowledge_root>/.athenaeum.lock`` so overlapping runs (nightly cron +
    manual) don't race wiki writes, sidecar appends, or the API-call budget.
    """
    group = parser.add_argument_group("run lock (single-machine, issue athenaeum#309)")
    group.add_argument(
        "--wait",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Block up to SECONDS for the run lock instead of failing fast. "
        "Default: ATHENAEUM_LOCK_TIMEOUT env, then athenaeum.yaml "
        "librarian.lock_timeout, then " + (default_wait_help or "0 (fail fast)") + ".",
    )
    group.add_argument(
        "--force",
        action="store_true",
        help="Break the run lock even if a process is still holding it (the "
        "current holder is logged first) and proceed. Use ONLY when you are "
        "certain the holder is hung or dead; never run two --force invocations "
        "concurrently.",
    )


def command_name(args: argparse.Namespace, default: str = "") -> str:
    """The full subcommand path, e.g. ``decisions recompare`` (not just ``decisions``).

    A group parser records its subcommand under ``<group>_target``; absent
    that (or a bare ``Namespace`` from a direct call) fall back to *default*.
    """
    top = getattr(args, "command", None)
    if not top:
        return default
    sub = getattr(args, f"{str(top).replace('-', '_')}_target", None)
    return f"{top} {sub}" if sub else str(top)


def disabled_noop(command: str, cache_dir: Path | None = None) -> int:
    """Print the kill-switch no-op line for *command* and return exit code 0.

    The one shape every compile-side command emits when compilation is
    disabled (athenaeum#379): ``run`` and ``session-end`` use it up front, and
    :func:`exit_when_compile_disabled` uses it when a model-client builder
    refuses. The builders read the switch at its default location (env, then
    the default cache directory), so a builder-raised refusal passes no
    *cache_dir* here.
    """
    import json

    from athenaeum.killswitch import current_state

    state = current_state(cache_dir)
    print(
        json.dumps(
            {
                "command": command,
                "noop": True,
                "reason": "disabled",
                "scope": state.scope,
                "source": state.source,
            }
        )
    )
    sys.stdout.flush()
    return 0


_Command = Callable[[argparse.Namespace], int]

#: The commands, or groups of them, that :func:`exit_when_compile_disabled` decorates.
_SWITCHED_OFF_WITH_COMPILE: set[str] = set()


def exit_when_compile_disabled(command: str) -> Callable[[_Command], _Command]:
    """Decorate a command entry point: a disabled compile aspect exits like ``run``.

    Checks the compile aspect up front, before any lock or work, so a switch
    that is already off is never raced by non-model work. The builder-level
    :class:`athenaeum.killswitch.DisabledError` stays as the backstop (a switch
    flipped mid-command); it is caught here too. Both return
    :func:`disabled_noop`'s exit code. *command* is the name a direct call reports: of the
    command, of a group all of whose commands stop, or with `` --apply`` when only that does.
    """
    _SWITCHED_OFF_WITH_COMPILE.add(command)

    def decorate(fn: _Command) -> _Command:
        @functools.wraps(fn)
        def wrapper(args: argparse.Namespace) -> int:
            from athenaeum.killswitch import DisabledError, is_disabled

            if is_disabled("compile"):
                return disabled_noop(command_name(args, command))
            try:
                return fn(args)
            except DisabledError:
                return disabled_noop(command_name(args, command))

        return wrapper

    return decorate


def lock_held_exit(exc: Exception) -> int:
    """Print a lock refusal and return :data:`EXIT_LOCK_HELD` (athenaeum#3362).

    The one place "could not take the lock, retry later" becomes an exit code.
    """
    print(f"error: {exc}", file=sys.stderr)
    return EXIT_LOCK_HELD


def _acquire_or_exit(
    store: storage.StorageFacade,
    args: argparse.Namespace,
    config: dict[str, Any] | None = None,
    *,
    default_wait: float = 0.0,
) -> "RunLock | int":
    """Acquire the run lock or return :data:`EXIT_LOCK_HELD` (issue athenaeum#309).

    Returns an acquired :class:`~athenaeum.storage.runlock.RunLock` on success (the
    caller must ``release()`` it, ideally in a ``finally``), or the
    :data:`EXIT_LOCK_HELD` exit code after printing the holder to stderr; or 1 when the
    knowledge folder does not exist, which is then not made (athenaeum#4592).
    The ``--wait`` flag overrides the resolved default timeout. *default_wait*
    is what a command waits when neither ``--wait``, ``ATHENAEUM_LOCK_TIMEOUT``
    nor ``librarian.lock_timeout`` says (0 = fail fast; athenaeum#3362).
    """
    from athenaeum.run_settings import (
        resolve_lock_break_stale_after,
        resolve_lock_heartbeat_interval,
        resolve_lock_timeout,
        resolve_lock_warn_stale_after,
    )
    from athenaeum.storage import LockHeld, RunLock

    knowledge_dir = store.directory()
    if not local.probe(knowledge_dir).exists:
        # The lock would make the folder, and a mistyped path then looks like a store.
        print(f"Knowledge directory not found: {knowledge_dir}", file=sys.stderr)
        return 1
    wait = getattr(args, "wait", None)
    if wait is None:
        wait = resolve_lock_timeout(config, default=default_wait)
    lock = RunLock(
        knowledge_dir,
        wait=wait,
        force=getattr(args, "force", False),
        break_stale_after=resolve_lock_break_stale_after(config),
        warn_stale_after=resolve_lock_warn_stale_after(config),
        # Issue athenaeum#1271: guaranteed background heartbeat-bump interval,
        # independent of caller progress.
        heartbeat_interval=resolve_lock_heartbeat_interval(config),
    )
    try:
        lock.acquire()
    except LockHeld as exc:
        return lock_held_exit(exc)
    return lock


def rebuild_recall_index(
    store: storage.StorageFacade,
    cfg: dict[str, Any],
    args: argparse.Namespace,
) -> None:
    """Rebuild the recall index after a mutating command applies.

    Factored out of ``_cmd_decay.py`` (issue athenaeum#1625) so
    ``_cmd_retire.py``'s ``athenaeum retire --apply`` triggers the
    IDENTICAL rebuild ``athenaeum decay-sweep --apply`` does, rather than a
    second, driftable copy — both resolve ``--backend``/``--cache-dir`` off
    the same ``args`` shape (see ``add_decay_subparser`` / ``add_retire_subparser``,
    which both add those two flags). A rebuild failure is reported but
    never fails the caller's mutating command (the git commit already
    landed). Which indexes that covers is
    :func:`athenaeum.search.refresh_search_indexes`'s to say (athenaeum#4418).
    """
    from athenaeum.recall_settings import resolve_search_backend
    from athenaeum.search import refresh_search_indexes

    # Issue athenaeum#2458: ONE resolution rule for `search_backend` —
    # `resolve_search_backend` (yaml > shipped default), never an inline
    # `.get(..., "fts5")` whose fallback fired on any config dict that did
    # not come from `load_config`. An explicit `--backend` still wins.
    backend = getattr(args, "backend", None) or resolve_search_backend(cfg)
    cache_dir = local.probe(resolve_cache_dir(getattr(args, "cache_dir", None))).resolved
    local.ensure_cache_root(cache_dir)
    try:
        built = refresh_search_indexes(store, cache_dir, backend=backend, config=cfg)
        if built.vector_unavailable is not None:
            backend = built.backend
        print(f"  recall index rebuilt ({backend}): {built.pages} page(s).")
    except Exception as exc:  # noqa: BLE001 - rebuild failure must not fail the caller
        print(
            f"  WARN recall index rebuild failed ({type(exc).__name__}): {exc}",
            file=sys.stderr,
        )


def refresh_index_after_run(
    store: storage.StorageFacade,
    cache_dir: Path | None,
    *,
    wiki: Path | None = None,
    command: str = "run",
    only_update: bool = False,
) -> None:
    """Bring the search index up to date with what a command just changed.

    The one step behind every command that changes pages or notes: ``athenaeum run``
    calls it with the defaults, and :func:`refreshing_index` for all the others.

    Issue athenaeum#3090: ``run`` writes wiki pages and deletes compiled raw
    notes, so without this a later ``recall`` sees the pre-run index (a ghost
    hit for the deleted note, no compiled page) until a separate ``reindex`` or
    ``session-end``. Uses the same incremental :func:`reindex` ``session-end``
    uses, gated on the same cheap manifest diff so an unchanged corpus costs
    no embedding work. A failure here is reported on stderr but never changes
    the command's exit code: the command succeeded or failed on its own terms.

    *wiki* is the wiki folder the command compiled into when the caller named one
    (``--wiki-root``); it is handed to the reindex as given, as before, so a wiki
    other than the store's default one is the one indexed. ``None`` means the
    store's own wiki.

    With *only_update* the vector index is never rebuilt in full, however it was left,
    and no more than :data:`~athenaeum.search.ONLY_UPDATE_PAGES` pages are embedded: more
    can take an hour, which only ``run`` and ``reindex`` may spend. Past that the FTS5
    index is refreshed and pages that are gone leave the vector index; stderr and
    ``athenaeum doctor`` say that the rest waits.
    """
    from athenaeum import index_refresh_owed
    from athenaeum.search import (
        IndexBusy,
        index_is_of_another_wiki,
        refresh_exact_name_index,
        reindex_would_change,
        undo_killed_commit,
    )
    from athenaeum.storage import load_config, location_of

    resolved = resolve_cache_dir(cache_dir)
    try:
        root = store.directory()
        seen = index_refresh_owed.seen(resolved, root)
        config = load_config(root)
        location = None if wiki is None else location_of(store, wiki, "wiki")
        if only_update and index_is_of_another_wiki(store, resolved, location):
            # One cache, two knowledge folders: a command on the second must not replace
            # the index the first one's searches read.
            print(
                f"note: {command} did not refresh the search index in {resolved}: it belongs "
                "to another wiki folder. `athenaeum reindex` replaces it.",
                file=sys.stderr,
            )
            left = index_refresh_owed.vector_left(resolved)  # the other folder's
            index_refresh_owed.settle(
                resolved, root, seen, vector_left=None if left is None else left[1]
            )
            return
        # Else an index that only a killed commit made unreadable reads as unusable.
        undo_killed_commit(resolved)
        pending = reindex_would_change(
            store, wiki_location=location, cache_dir=cache_dir, config=config, backend=None
        )
        if not pending:
            index_refresh_owed.settle(resolved, root, seen)
            return
        if getattr(pending, "only_fts5", False):
            if not isinstance(
                refresh_exact_name_index(
                    store,
                    resolved,
                    config=config,
                    wiki_location=location,
                    lock_wait=INDEX_LOCK_WAIT_SEC,
                ),
                Exception,
            ):
                index_refresh_owed.settle(resolved, root, seen)
            return
        if only_update:
            _update_index(store, resolved, config, location, (root, seen), command)
            return
        # Here, not above: it loads the whole compile, model client included.
        from athenaeum.librarian import reindex

        reindex(
            store,
            wiki_location=location,
            cache_dir=cache_dir,
            config=config,
            incremental=True,
        )
    except IndexBusy as exc:
        print(
            f"WARNING: {command} finished but the search index was not refreshed: {exc}. "
            "The next `athenaeum ingest` or `athenaeum run` refreshes it.",
            file=sys.stderr,
        )
    # Deliberately broad (athenaeum#3124). The refresh reaches the config
    # loader, the manifest diff, the embedding backend and its on-disk index,
    # each of which can raise its own error types (a corrupt index file, a
    # missing optional backend, a full disk). The index is a cache that the
    # next ``run``, ``session-end`` or ``reindex`` rebuilds, while the compile
    # it follows has already committed its pages. So no refresh failure may
    # turn a finished compile into a failed ``run``: report it and keep the
    # compile's exit code. ``BaseException`` (Ctrl-C, ``SystemExit``) is not
    # caught.
    except Exception as exc:  # noqa: BLE001 - never mask the compile's result
        print(
            f"WARNING: {command} finished but the search index refresh failed "
            f"({type(exc).__name__}: {exc}); run `athenaeum reindex`.",
            file=sys.stderr,
        )


def _update_index(
    store: storage.StorageFacade,
    cache_dir: Path,
    config: dict[str, Any],
    location: str | None,
    owed: tuple[Path, frozenset[str]],
    command: str,
) -> None:
    """The refresh of :func:`refresh_index_after_run` that never embeds the whole corpus.

    *owed* is the knowledge folder and the marks seen before the refresh began.
    """
    from athenaeum import index_rebuild_marker, index_refresh_owed
    from athenaeum.search import (
        FullRebuildNeeded,
        drop_gone_vectors,
        index_reuse_state,
        refresh_exact_name_index,
        refresh_search_indexes,
    )

    local.ensure_cache_root(cache_dir)
    _cache, backend, stored, reason = index_reuse_state(cache_dir, config=config, backend=None)
    if backend == "vector":
        if stored is None:
            reason = "it was never built"
        elif reason is None:
            marker = index_rebuild_marker.read_marker(cache_dir)
            if marker is not None and marker.attempt_started_at is not None:
                reason = "an earlier full rebuild did not finish"
        if reason is not None:
            built = refresh_exact_name_index(
                store,
                cache_dir,
                config=config,
                wiki_location=location,
                lock_wait=INDEX_LOCK_WAIT_SEC,
            )
            if isinstance(built, Exception):
                return  # logged there; the mark stays
    if backend != "vector" or reason is None:
        try:
            refresh_search_indexes(
                store,
                cache_dir,
                config=config,
                wiki_location=location,
                lock_wait=INDEX_LOCK_WAIT_SEC,
                only_update=True,
            )
            return
        except FullRebuildNeeded as exc:
            reason = str(exc)
    if stored is not None:
        drop_gone_vectors(cache_dir, lock_wait=INDEX_LOCK_WAIT_SEC)
    print(
        f"note: {command} left the vector index behind: {reason}. `athenaeum run` or "
        "`athenaeum reindex` catches it up; until then searches by meaning use what is "
        "there.",
        file=sys.stderr,
    )
    index_refresh_owed.settle(cache_dir, *owed, vector_left=reason)


#: Seconds a refresh waits for another build of the same index before it leaves the work
#: to the next pass.
INDEX_LOCK_WAIT_SEC = 10.0

#: Commands that answer for hours. They refresh nothing when they end; each change they
#: make leaves a mark, and the next ``ingest`` or ``run`` refreshes the index.
_SERVERS = frozenset({"serve", "viewer", "demo"})


@contextlib.contextmanager
def refreshing_index(args: argparse.Namespace) -> Iterator[None]:
    """Run one command, then refresh the search index if it changed a page or a note.

    Wraps every command in ``cli.main``, so none needs a call of its own, and one that
    returns early or fails half way is covered too. The storage engines say whether a
    page changed (``storage.page_changes``); a command that changed none
    costs nothing. ``ingest`` is also the pass that repairs: it looks, in one
    small file, whether an earlier refresh is still owed.

    The command has released the run lock by now, so nothing waits for the refresh.
    """
    from athenaeum import index_refresh_owed

    root = _command_root(args)
    if root is None:
        yield
        return
    given = getattr(args, "cache_dir", None)
    cache_dir = resolve_cache_dir(Path(given) if given else None)
    serves = args.command in _SERVERS

    def mark() -> None:
        index_refresh_owed.record(cache_dir, root, every=serves)

    with page_changes.recording(mark, every=serves):
        try:
            yield
        except KeyboardInterrupt:
            raise  # the mark is left for the next pass
        except BaseException:
            if not serves:
                _refresh_if_owed(args, cache_dir)
            raise
        if serves:
            return
        _refresh_if_owed(args, cache_dir)


def _refresh_if_owed(args: argparse.Namespace, cache_dir: Path) -> None:
    from athenaeum import index_refresh_owed

    root = _command_root(args)
    if root is None:
        return
    if not page_changes.pending() and not (
        _is_repairing_pass(args, root) and index_refresh_owed.seen(cache_dir, root)
    ):
        return
    if not local.probe(root / "wiki").is_dir:
        return
    try:
        store = storage.facade_for(root)
    except Exception as exc:  # noqa: BLE001 - the command's own result stands
        print(
            f"WARNING: {args.command} finished but the search index was not refreshed "
            f"({type(exc).__name__}); run `athenaeum reindex`.",
            file=sys.stderr,
        )
        return
    refresh_index_after_run(store, cache_dir, command=args.command, only_update=True)


def _command_root(args: argparse.Namespace) -> Path | None:
    """The knowledge folder the command works on: the one given, else the default.

    ``None`` for ``test-mcp``, which works on a throwaway folder of its own.
    """
    if args.command == "test-mcp":
        return None
    for name in ("knowledge_root", "path"):
        given = getattr(args, name, None)
        if isinstance(given, Path):
            return given
    wiki = getattr(args, "wiki_root", None)
    if isinstance(wiki, Path):
        return wiki.expanduser().absolute().parent
    return _resolve_knowledge_root(args)


def _is_repairing_pass(args: argparse.Namespace, root: Path) -> bool:
    if args.command != "ingest" or args.dry_run or getattr(args, "evaluate_only", False):
        return False
    from athenaeum.quiesce import read_quiesce_state

    return read_quiesce_state(root) is None


def add_path_json_args(parser: argparse.ArgumentParser) -> None:
    """The ``--path`` (knowledge directory) and ``--json`` flags shared by the
    ``_cmd_*`` subcommand families (athenaeum#3385)."""
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )
