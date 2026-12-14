# SPDX-License-Identifier: Apache-2.0
"""``athenaeum quiesce`` — operator control over the sentinel that pauses
``ingest --if-triggered`` (issue athenaeum#1898).

Three modes on ONE subcommand, mutually exclusive:

- ``athenaeum quiesce --for <duration> --reason <text>`` — write a new
  sentinel (:func:`athenaeum.quiesce.write_quiesce`), overwriting any
  existing one. ``<duration>`` is ``<number>[h|m|s]`` (default unit ``h`` —
  see :func:`_parse_duration`), e.g. ``2h``, ``90m``, ``3600s``, or a bare
  ``2`` (hours). Rejected with a plain stderr error (exit 1) when the
  duration is non-positive, exceeds the configured maximum
  (``librarian.quiesce.max_hours``, default 6h — see
  :func:`athenaeum.config.resolve_quiesce_max_hours`), or (issue
  athenaeum#1965) names a holder different from an ACTIVE sentinel already
  on disk, unless ``--force`` is given — a holder may always extend its OWN
  quiesce.
- ``athenaeum quiesce --release`` — remove the sentinel
  (:func:`athenaeum.quiesce.release_quiesce`). Idempotent: releasing an
  already-absent sentinel is a successful no-op, not an error. Holder-aware
  (issue athenaeum#1965): refuses (exit 1) when an ACTIVE sentinel on disk
  names a different holder than this invocation's (``--holder``, or the
  same ``_default_holder()`` derivation ``--for`` uses), unless ``--force``
  is given.
- ``athenaeum quiesce --status`` — read-only readout of the current sentinel
  (:func:`athenaeum.quiesce.read_quiesce_state`), or its absence. Never
  writes anything; always exits 0.

Every mode prints one JSON object on stdout, mirroring ``athenaeum ingest``'s
own summary convention (:mod:`athenaeum._cmd_index`). A refused ``--release``
or ``--for`` additionally sets ``"refused": true`` and reports the on-disk
``"holder"`` — see :func:`cmd_quiesce` for the exact shape; this
distinguishes a refusal from the pre-existing "nothing was there"
``released: false`` case, which the library's return value alone cannot
(issue athenaeum#1965). A ``--release`` refusal ALSO sets
``"holder_conflict"``: ``true`` only when the on-disk holder is known and
genuinely differs from this invocation's (and ``--force`` wasn't given,
since force bypasses the holder check entirely) — ``false`` means the
sentinel is still on disk for some OTHER reason (a malformed/unreadable
sentinel, or an ``OSError`` unlinking it, e.g. a permissions problem),
which ``--holder``/``--force`` cannot fix (PR athenaeum#1973 review
finding: the original version of this conflated the two, including the
nonsensical "held by X, not X" when the caller's own sentinel hit a
permissions error).

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — see
``cli.py``'s module docstring. This module owns presentation and duration
parsing only; every read/write/release of the sentinel itself is
:mod:`athenaeum.quiesce`'s job.
"""

from __future__ import annotations

import argparse
import getpass
import json
import socket
import sys
from datetime import timedelta
from pathlib import Path

from athenaeum import storage
from athenaeum.clock import now_iso
from athenaeum.config import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.quiesce import (
    QuiesceDurationExceeded,
    QuiesceHeldByAnother,
    quiesce_path,
    read_quiesce_state,
    release_quiesce,
    write_quiesce,
)
from athenaeum.storage import load_config, local


def _parse_duration(value: str) -> timedelta:
    """Argparse type for ``--for``: ``<number>[h|m|s]``, default unit hours.

    Mirrors the argparse-type pattern used elsewhere in this codebase
    (:func:`athenaeum._cli_shared._positive_int`,
    :func:`athenaeum._cli_shared._iso_date`): a malformed value is a loud
    :exc:`argparse.ArgumentTypeError` at PARSE time, not a silent fallback.
    The configured-maximum cap (``librarian.quiesce.max_hours``) is a
    SEPARATE, config-dependent check performed later in :func:`cmd_quiesce`
    — this function only parses shape, it has no config to consult yet.
    """
    text = value.strip().lower()
    if not text:
        raise argparse.ArgumentTypeError("--for must not be empty")
    unit = text[-1]
    if unit in ("h", "m", "s"):
        number_part = text[:-1]
    else:
        unit = "h"
        number_part = text
    try:
        number = float(number_part)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid --for duration (expected <number>[h|m|s], e.g. 2h, "
            f"90m, 3600s): {value!r}"
        ) from None
    if number <= 0:
        raise argparse.ArgumentTypeError(f"--for must be positive, got {value!r}")
    seconds = number * {"h": 3600, "m": 60, "s": 1}[unit]
    return timedelta(seconds=seconds)


def _default_holder() -> str:
    """``<user>@<hostname>``, the auto-derived default for ``--holder``.

    A lane that wants a more specific self-identification (e.g. a hestia
    lane name rather than the OS user) passes ``--holder`` explicitly; most
    interactive/ad hoc invocations — including AC1's literal
    ``athenaeum quiesce --for 2h --reason x`` (issue athenaeum#1898), which
    supplies no ``--holder`` at all — rely on this default.
    """
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 — getuser() can raise in odd environments
        user = "unknown"
    return f"{user}@{socket.gethostname()}"


def _read_on_disk_holder(
    store: storage.StoreArg | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> str | None:
    """Best-effort ``holder`` read for a refusal report (issue athenaeum#1965).

    Tolerant like :func:`athenaeum.quiesce.read_quiesce_state`'s own parse,
    but deliberately NOT routed through that function: a refusal can only
    happen for an ACTIVE sentinel (the contested case), so by the time this
    is called the file is known to still exist — this just re-reads the
    ``holder`` field to report it, without re-deriving activity/expiry.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    try:
        text = local.text("quiesce_marker", root=knowledge_dir).read()
        raw = None if text is None else json.loads(text)
    except (OSError, ValueError):
        return None
    if isinstance(raw, dict):
        candidate = raw.get("holder")
        if isinstance(candidate, str):
            return candidate
    return None


def cmd_quiesce(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum quiesce``'s three mutually exclusive modes."""
    knowledge_root = (
        local.probe(args.path.expanduser()).resolved if args.path else DEFAULT_KNOWLEDGE_ROOT
    )

    # --status is read-only and takes no identity/scope arguments at all
    # (issue athenaeum#1965 adds --force to that list; --holder was already
    # here). --release, unlike --status, now legitimately takes --holder
    # and --force (it derives/accepts the caller's holder the same way the
    # default set mode does) -- only --for/--reason remain nonsensical
    # alongside it.
    if args.status and (
        args.for_duration is not None
        or args.reason is not None
        or args.holder is not None
        or args.force
    ):
        print(
            "error: --for/--reason/--holder/--force cannot be combined with "
            "--status — pick exactly one of the three quiesce modes.",
            file=sys.stderr,
        )
        return 1

    if args.release and (args.for_duration is not None or args.reason is not None):
        print(
            "error: --for/--reason cannot be combined with --release — "
            "pick exactly one of the three quiesce modes.",
            file=sys.stderr,
        )
        return 1

    if args.release:
        holder = args.holder or _default_holder()
        path = quiesce_path(knowledge_root)
        existed_before = local.probe(path).is_file
        released = release_quiesce(knowledge_root, holder=holder, force=args.force)
        # The library's `False` is ambiguous by design (issue athenaeum#1965)
        # -- and NOT just between "nothing was there" and "refused": a
        # STILL-on-disk sentinel after a failed release can ALSO mean the
        # pre-existing `release_quiesce` OSError path fired (e.g. EACCES
        # unlinking the sentinel or its directory), which has nothing to do
        # with holders at all (Sentry/Seer finding on PR athenaeum#1973 --
        # the original version of this block reported that case as a holder
        # conflict, including the nonsensical "held by X, not X" when the
        # caller's own sentinel hit a permissions error). Resolve ALL of
        # that here, never in the library:
        refused = existed_before and not released and local.probe(path).is_file
        payload: dict[str, object] = {
            "command": "quiesce",
            "action": "release",
            "released": released,
        }
        if refused:
            on_disk_holder = _read_on_disk_holder(knowledge_root)
            # A holder conflict requires the on-disk holder to be KNOWN and
            # to actually DIFFER from this invocation's -- and `force`
            # bypasses the holder check entirely in `release_quiesce`, so a
            # still-on-disk sentinel under `--force` is never a holder
            # conflict either (it's necessarily the OSError path, since
            # `force=True` never refuses on holder grounds). Anything else
            # that leaves the file in place is a removal failure: unknown
            # holder (malformed sentinel, unreadable file) or a holder that
            # matches but still couldn't be unlinked.
            holder_conflict = (
                not args.force
                and on_disk_holder is not None
                and on_disk_holder != holder
            )
            payload["refused"] = True
            payload["holder_conflict"] = holder_conflict
            if on_disk_holder is not None:
                payload["holder"] = on_disk_holder
            print(json.dumps(payload))
            if holder_conflict:
                print(
                    f"error: quiesce sentinel is held by {on_disk_holder!r}, "
                    f"not {holder!r}; pass --holder matching the sentinel's "
                    "holder, or --force, to release it anyway.",
                    file=sys.stderr,
                )
            else:
                print(
                    "error: failed to release the quiesce sentinel; it is "
                    "still on disk. This is not a holder conflict -- "
                    "--holder/--force will not help -- see the logged "
                    "warning for the underlying OSError (e.g. a permissions "
                    "problem removing the sentinel or its directory).",
                    file=sys.stderr,
                )
            return 1
        print(json.dumps(payload))
        return 0

    if args.status:
        state = read_quiesce_state(knowledge_root)
        if state is None:
            payload = {
                "command": "quiesce",
                "action": "status",
                "active": False,
            }
        else:
            payload = {
                "command": "quiesce",
                "action": "status",
                "active": True,
                "holder": state.holder,
                "reason": state.reason,
                "created_at": now_iso(state.created_at),
                "expires_at": now_iso(state.expires_at),
            }
        print(json.dumps(payload))
        return 0

    # Default mode: set a new sentinel. --for/--reason are required together
    # here (argparse cannot express "required unless --release/--status" —
    # both flags default to None/False, so this is a runtime check).
    if args.for_duration is None or not args.reason:
        print(
            "error: --for and --reason are required unless --release or "
            "--status is given.",
            file=sys.stderr,
        )
        return 1

    holder = args.holder or _default_holder()
    cfg = load_config(knowledge_root)
    try:
        state = write_quiesce(
            knowledge_root,
            holder=holder,
            reason=args.reason,
            for_duration=args.for_duration,
            config=cfg,
            force=args.force,
        )
    except QuiesceHeldByAnother as exc:
        existing = read_quiesce_state(knowledge_root)
        print(
            json.dumps(
                {
                    "command": "quiesce",
                    "action": "set",
                    "refused": True,
                    "holder": existing.holder if existing is not None else None,
                }
            )
        )
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except QuiesceDurationExceeded as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "command": "quiesce",
                "action": "set",
                "holder": state.holder,
                "reason": state.reason,
                "created_at": now_iso(state.created_at),
                "expires_at": now_iso(state.expires_at),
            }
        )
    )
    return 0


def add_quiesce_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum quiesce`` on ``subparsers`` (issue athenaeum#1898)."""
    parser = subparsers.add_parser(
        "quiesce",
        help="Pause `ingest --if-triggered` without touching the run lock: --for/--reason sets a "
        "sentinel, --release clears it, --status reads it. A cooperative alternative to "
        "`launchctl bootout` for corpus write lanes.",
    )
    parser.add_argument(
        "--path",
        type=Path,
        default=None,
        help="Knowledge directory the sentinel lives next to the run lock "
        "under (default: ~/knowledge).",
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--release",
        action="store_true",
        help="Remove the quiesce sentinel, if present. Idempotent — a "
        "no-op, not an error, when nothing is quiesced. Refuses (exit 1) "
        "when an ACTIVE sentinel belongs to a different --holder, unless "
        "--force is given. Mutually exclusive with --status and with "
        "--for/--reason; --holder and --force ARE allowed alongside it.",
    )
    mode.add_argument(
        "--status",
        action="store_true",
        help="Read-only: report whether a sentinel is currently active "
        "(and its holder/reason/expiry if so). Never writes anything, "
        "always exits 0. Mutually exclusive with --release and with "
        "--for/--reason/--holder/--force.",
    )

    parser.add_argument(
        "--for",
        dest="for_duration",
        type=_parse_duration,
        default=None,
        metavar="DURATION",
        help="How long to quiesce, as <number>[h|m|s] (default unit hours), "
        "e.g. 2h, 90m, 3600s. Capped at the configured maximum "
        "(librarian.quiesce.max_hours, default 6h) — a longer request is "
        "rejected with a clear error, never silently clamped. Required "
        "(together with --reason) unless --release or --status is given.",
    )
    parser.add_argument(
        "--reason",
        default=None,
        help="Free-text reason recorded in the sentinel, for `--status` and "
        "for the log line `ingest --if-triggered` emits when it finds an "
        "active quiesce. Required (together with --for) unless --release "
        "or --status is given.",
    )
    parser.add_argument(
        "--holder",
        default=None,
        help="Who/what is holding the quiesce, recorded in the sentinel. "
        "Default: '<user>@<hostname>' (see _default_holder) — pass this "
        "explicitly for a lane that wants a more specific self-identification "
        "(e.g. a hestia lane name) than the OS user. Also usable with "
        "--release, to identify the caller asking to release.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Override the holder check: with --release, remove a sentinel "
        "held by a DIFFERENT holder; with the default set mode, overwrite "
        "an ACTIVE sentinel held by a different holder. Without --force, "
        "both cases are refused (exit 1) rather than silently clobbering "
        "another party's quiesce. Rejected in combination with --status.",
    )
    parser.set_defaults(func=cmd_quiesce)
