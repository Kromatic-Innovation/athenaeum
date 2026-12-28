# SPDX-License-Identifier: Apache-2.0
"""Tier-2 static context-file adapter for OpenAI Codex (issue athenaeum#1364).

Renders one periodic snapshot of Athenaeum recall to a plain markdown file
(default ``~/.codex/athenaeum-context.md``) that ``~/.codex/AGENTS.md``
points Codex at. Built against the documented sidecar contract
(``docs/extending/sidecar-adapter-contract.md`` §3.1) and changes nothing in
the core.

Contract shape (§3.1): one :func:`athenaeum.context.build_context` call per
refresh with an empty ``exclude`` set and ``use_llm=False``; the envelope's
``render.text`` is written verbatim; nothing but that text, the backend name
and adapter-owned header lines reach disk (§1.1). The per-turn wrapper and
its seen-file bookkeeping are deliberately NOT used: a snapshot replaced each
cycle would shrink to empty.

Findings against the contract (none needs a core change):

- F1: push telemetry is shaped for Tier 1 (hard-coded source, needs a session
  id), so a Tier-2 refresh records none.
- F2: the overflow breadcrumb lives inside ``render.text``; it is written
  verbatim and the adapter's own preamble points at the ``athenaeum recall``
  CLI so that line stays actionable.
- F3: the contract does not distinguish a file the host loads from a file the
  agent is told to read; this adapter is the second kind.

Egress (option B, fail closed): if any candidate's audience is non-public the
whole snapshot is withheld. The decision is whole-snapshot; no bullet is ever
filtered or re-rendered (§2.2).

Layering: L5 (presentation), a process-level scheduled job like the other
adapters and every ``_cmd_*.py`` module.
"""

from __future__ import annotations

import functools
import logging
import sys
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from athenaeum.context import build_context
from athenaeum.killswitch import is_disabled
from athenaeum.models import parse_audience_index_string
from athenaeum.recall_settings import resolve_recall_cap_ceiling, resolve_search_backend
from athenaeum.storage import AccessDenied, BackendKeyError, load_config, local

RENDER_VERSION = "v1"
SESSION_ID = "codex-context-refresh"
DEFAULT_OUTPUT = Path("~/.codex/athenaeum-context.md")
DEFAULT_INTERVAL_SECONDS = 900

STATUS_OK = "ok"
STATUS_EMPTY = "empty"
STATUS_DISABLED = "disabled"
STATUS_FAILED = "refresh-failed"
STATUS_WITHHELD = "withheld"

HEADER_MARKER = (
    f"<!-- athenaeum:codex-context {RENDER_VERSION} — machine-written by "
    "`athenaeum codex-context`; replaced wholesale on every refresh; do not edit -->"
)
END_MARKER = "<!-- athenaeum:codex-context end -->"

FRESHNESS_RULE = (
    "Freshness rule: this is a periodic snapshot, not a per-turn lookup. If the "
    "current UTC time is later than stale_after, treat everything below as STALE: "
    'do not rely on it as current, and run `athenaeum recall "<topic>"` for live '
    "results."
)
PREAMBLE = (
    "Wiki pages relevant to the configured topics (snapshot; run "
    '`athenaeum recall "<topic>"` for details):'
)

_BODIES = {
    STATUS_EMPTY: "No wiki pages matched the configured topics at generated_at.",
    STATUS_DISABLED: "Athenaeum recall is disabled (kill switch); no context is being pushed.",
    STATUS_FAILED: (
        "STALE: the last refresh failed; no snapshot is available. "
        "Run `athenaeum recall` for live results."
    ),
    STATUS_WITHHELD: "Snapshot withheld: at least one matching page is not public.",
}


def _utc(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def render_snapshot(
    status: str,
    *,
    render_text: str,
    backend: str,
    interval_seconds: int,
    generated_at: datetime,
    stale_after: datetime,
) -> str:
    """Pure render of the snapshot file. Only ``ok`` carries bullets."""
    body = f"{PREAMBLE}\n{render_text}" if status == STATUS_OK else _BODIES[status]
    return (
        "\n".join(
            [
                HEADER_MARKER,
                "# Athenaeum knowledge snapshot",
                "",
                f"- status: {status}",
                f"- refresh_interval_seconds: {interval_seconds}",
                f"- generated_at: {_utc(generated_at)}",
                f"- stale_after: {_utc(stale_after)}",
                f"- backend: {backend}",
                "",
                FRESHNESS_RULE,
                "",
                body,
                END_MARKER,
            ]
        )
        + "\n"
    )


def _has_non_public(candidates: list[dict[str, Any]]) -> bool:
    for cand in candidates:
        _roles, is_public = parse_audience_index_string(str(cand.get("audience", "") or ""))
        if not is_public:
            return True
    return False


def _classify(envelope: dict[str, Any], cache_dir: Path) -> str:
    candidates = envelope.get("candidates") or []
    if candidates:
        return STATUS_WITHHELD if _has_non_public(candidates) else STATUS_OK
    if is_disabled("recall", cache_dir=cache_dir):
        return STATUS_DISABLED
    return STATUS_EMPTY


class _QueryFailures(logging.Handler):
    """The reasons ``build_context`` gave for dropping an index query.

    It degrades a refused query to no candidates, so its warning is the only sign that an
    empty result was not an answer (athenaeum#4046).
    """

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.reasons: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if message.startswith("FTS5 query failed"):
            self.reasons.append(message.rpartition(": ")[2])


def _missing_index(cache_dir: Path) -> str | None:
    """Why there is nothing to search, or ``None`` when an index is there."""
    if local.probe(cache_dir / "wiki-index.db").is_file:
        return None
    return f"no wiki-index.db in {cache_dir}"


def _has_good_snapshot(target: Path) -> bool:
    if str(target) == "-":
        return False
    try:
        found = local.export(target.expanduser()).read_versioned()
    except (AccessDenied, local.LocalRefusal, BackendKeyError):
        raise
    except OSError:
        return False
    return found is not None and f"\n- status: {STATUS_OK}\n".encode() in found[0]


def _as_hook(fn: Callable[..., int]) -> Callable[..., int]:
    """Run *fn* as the system caller ``hook`` (athenaeum#3237)."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> int:
        from athenaeum import access
        from athenaeum.request_context import acting_as

        with acting_as(access.context.hook()), access.authorizing():
            return fn(*args, **kwargs)

    return wrapper


@_as_hook
def refresh(
    seed: str,
    *,
    cache_dir: Path,
    output: Path | None = None,
    n: int | None = None,
    backend: str | None = None,
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
    max_age_seconds: int | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> int:
    """Run one refresh and write the snapshot. Returns the process exit code.

    ``output=None`` means the default path; a path of ``-`` prints to stdout.

    ``backend=None`` and ``n=None`` (both defaults, issue athenaeum#2458)
    mean "whatever the deployment configured": they resolve through
    :func:`athenaeum.recall_settings.resolve_search_backend` and
    :func:`athenaeum.recall_settings.resolve_recall_cap_ceiling` respectively, off
    the SAME ``athenaeum.yaml`` every other recall surface reads. An
    explicit value (``--backend`` / ``--n``) still wins. Before that the
    backend was pinned to ``fts5`` and the ceiling to the bare
    ``RECALL_CAP_CEILING_DEFAULT`` constant, so a Codex snapshot ranked
    differently from the same query asked through the CLI or MCP and
    ignored ``recall.cap.ceiling`` (and its env override) entirely.
    """
    config = load_config()
    if backend is None:
        backend = resolve_search_backend(config)
    if n is None:
        n = resolve_recall_cap_ceiling(config)

    generated_at = now()
    max_age = max_age_seconds if max_age_seconds is not None else 2 * interval_seconds
    stale_after = generated_at + timedelta(seconds=max_age)
    target = output if output is not None else DEFAULT_OUTPUT

    code = 0
    unavailable: str | None = None
    failures = _QueryFailures()
    context_log = logging.getLogger("athenaeum.context")
    context_log.addHandler(failures)
    try:
        envelope = build_context(
            seed,
            SESSION_ID,
            cache_dir=cache_dir,
            n=n,
            search_backend=backend,
            exclude=frozenset(),
            use_llm=False,
        )
        status = _classify(envelope, cache_dir)
        if status == STATUS_EMPTY:
            unavailable = _missing_index(cache_dir) or next(iter(failures.reasons), None)
        if unavailable is not None:
            code = 1
            status = STATUS_FAILED
        text = render_snapshot(
            status,
            render_text=str((envelope.get("render") or {}).get("text", "")),
            backend=str(envelope.get("backend", backend)),
            interval_seconds=interval_seconds,
            generated_at=generated_at,
            stale_after=generated_at if unavailable is not None else stale_after,
        )
    except Exception as exc:  # noqa: BLE001 — any failure becomes a stale tombstone
        print(f"codex-context: refresh failed: {type(exc).__name__}", file=sys.stderr)
        # A database error is the index refusing to be read (athenaeum#4046); this
        # module may not import sqlite3, so it goes by the exception's home.
        # the system refusing the read, not the access layer (AccessDenied, a subclass)
        unreadable = isinstance(exc, PermissionError) and not isinstance(exc, AccessDenied)
        if type(exc).__module__.startswith("sqlite3") or unreadable:
            unavailable = str(exc)
        code = 1
        text = render_snapshot(
            STATUS_FAILED,
            render_text="",
            backend=backend,
            interval_seconds=interval_seconds,
            generated_at=generated_at,
            stale_after=generated_at,
        )
    finally:
        context_log.removeHandler(failures)

    if unavailable is not None:
        print(f"codex-context: the index is not available: {unavailable}", file=sys.stderr)
        if _has_good_snapshot(Path(target)):
            # Kept as it is: its own ``stale_after`` says when to stop trusting it.
            print("codex-context: kept the last good snapshot", file=sys.stderr)
            return code

    if str(target) == "-":
        sys.stdout.write(text)
    else:
        local.export(Path(target).expanduser()).write(text, private=True)
    return code
