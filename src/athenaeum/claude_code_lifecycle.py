# SPDX-License-Identifier: Apache-2.0
"""Claude Code lifecycle hooks as one console script (issue athenaeum#3361).

``athenaeum-claude-lifecycle <hook>`` ships the Claude Code hooks that drive
athenaeum's index and ingest, so a deployment registers an entry point instead
of carrying its own shell copy of this logic. The ``UserPromptSubmit`` hook is a
separate script, ``athenaeum-claude-hook`` (:mod:`athenaeum.claude_code_adapter`).

=================  ============  ===================================================
subcommand         event         what it does
=================  ============  ===================================================
``index-check``    SessionStart  memory-symlink check, drift check, writes the cache
                                 ``config.env`` and stopword list, bootstraps
                                 credentials, reports index freshness. Never
                                 rebuilds in the foreground: a missing index starts
                                 a detached ``rebuild``.
``drift-check``    SessionStart  reports memory files that are not committed (also
                                 run by ``index-check``).
``sidecar``        SessionStart  wiki pages whose head matches the working directory.
``precompact``     PreCompact    a reminder to save observations.
``session-end``    SessionEnd    starts a detached ``rebuild`` for the ending session
                                 and returns at once.
``rebuild``        (worker)      reference determination, then a change-gated,
                                 single-flight ``athenaeum session-end`` ingest and
                                 reindex, then the FTS5 secondary index.
=================  ============  ===================================================

Every hook exits 0 on any non-fatal problem; a session start or end must never
fail over an advisory. A hook that returns context to the model prints Claude
Code's JSON hook output (``hookSpecificOutput.additionalContext`` for
``SessionStart``, ``systemMessage`` for ``PreCompact``); advisories that were
always operator-facing go to stderr. ``rebuild`` returns 1 only when the rebuild
itself aborted, which leaves its success stamp un-advanced so the next trigger
retries.

The behaviour is a port of a reference deployment's shell hooks: the knowledge
store is reached only through :mod:`athenaeum.storage` (``dir_view`` for the
wiki and raw trees, :class:`~athenaeum.storage.Repository` for the git status
read) and machine-local files only through :mod:`athenaeum.storage.local`.

Layering: tier 8 (surfaces), like :mod:`athenaeum.claude_code_adapter`: a
process-level concern (stdin, exit codes, hook JSON) that runs as the system
caller ``hook``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from athenaeum import storage
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT, resolve_cache_dir
from athenaeum.env_flags import env_bool
from athenaeum.hook_status import unresolved_vector_failures, vector_built_at
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.storage import dir_view, local, repository

#: The text the ``PreCompact`` hook returns, verbatim from the reference hook.
PRECOMPACT_MESSAGE = (
    "[Knowledge checkpoint] Context is about to be compacted. If you learned any "
    "important facts this session (decisions, people, project status, architecture "
    "choices) that haven't been saved yet, call the `remember` MCP tool now before "
    "context is lost."
)

#: Paths under the knowledge root the drift check covers. The one place to extend.
DRIFT_PATHS: tuple[str, ...] = ("raw/auto-memory", "raw/retros", "wiki")

#: Working-directory segments the sidecar never uses as keywords (exact match).
SIDECAR_SKIP_WORDS = frozenset(
    {"Code", "Users", "home", "workspace", "src", "lib", "app", "var", "tmp", "usr"}
)
SIDECAR_MAX_RESULTS = 3
#: Lines of each page the sidecar matches keywords against.
SIDECAR_HEAD_LINES = 30

#: ``(env name, env var naming its 1Password reference)``. There is no default
#: reference: an unset variable skips that credential.
CREDENTIALS: tuple[tuple[str, str], ...] = (
    ("ANTHROPIC_API_KEY", "ATHENAEUM_OP_KEY_PATH"),
    ("JEV_API_KEY", "ATHENAEUM_OP_JEV_KEY_PATH"),
)

#: athenaeum's exit-code contract (``docs/reference/exit-codes.md``).
EXIT_GRACEFUL_PARTIAL = 75
#: What a command prints when it exits 75 because the run lock was refused
#: (``_cli_shared.lock_held_exit``); the exit code alone cannot tell the two apart.
_LOCK_REFUSED = re.compile(r"^error: .*(?:holds the lock|became a git repository)", re.MULTILINE)
EXIT_EXTERNAL_KILL = 124
_HARD_KILL_CODES = frozenset({EXIT_EXTERNAL_KILL, 137})

#: ``op read`` stderr that marks a rate limit worth retrying.
_OP_RATE_LIMIT_ANCHOR = "error initializing client:"

# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _env_int(name: str, default: int) -> int:
    """A non-negative integer from the environment, else *default*."""
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value >= 0 else default


def _knowledge_root() -> Path:
    return Path(os.environ.get("KNOWLEDGE_ROOT") or DEFAULT_KNOWLEDGE_ROOT).expanduser()


def _open_store() -> storage.StorageFacade:
    """The configured knowledge root's store, opened from its settings (athenaeum#3919).

    Raises when the storage config cannot be opened; each hook then skips its own work
    and says why on stdout (:func:`_store_failure`), never blocking the session.
    """
    from athenaeum.claude_code_adapter import open_hook_store

    return open_hook_store(_knowledge_root())


def _store_failure(skipped: str, exc: BaseException, additional_context: str = "") -> str:
    """The hook JSON naming why *skipped* did not run: ``systemMessage`` on stdout."""
    from athenaeum.claude_code_adapter import store_failure_message, store_failure_output

    return store_failure_output(
        store_failure_message(skipped, exc), additional_context or None, "SessionStart"
    )


def _wiki_root(store: storage.StorageFacade) -> Path:
    override = os.environ.get("KNOWLEDGE_WIKI_PATH")
    if override:
        return Path(override).expanduser()
    return store.directory("wiki")


def _cache_dir() -> Path:
    return resolve_cache_dir(None)


def _cache_path(name: str, cache_dir: Path) -> Path:
    """Where the cache kind *name* lives. Used only to read its metadata."""
    return local.cache_root(cache_dir).joinpath(local.kind(name).relpath)


def _mtime(path: Path) -> int:
    """Epoch-seconds mtime of *path*, or 0 when it does not exist."""
    found = local.probe(path).mtime
    return 0 if found is None else int(found)


def _stamp(dt: datetime | None) -> int:
    return 0 if dt is None else int(dt.timestamp())


def _newest_mtime(
    store: storage.StorageFacade,
    pattern: str | None = None,
    *,
    namespace: Literal["wiki", "raw"] = "wiki",
    override: str | None = None,
) -> int:
    """Newest mtime of the regular files in the store's *namespace* folder, else 0.

    A non-empty *override* (the folder an environment variable names) stands in for it.
    """
    folder = Path(override).expanduser() if override else store.directory(namespace)
    try:
        metas = dir_view(folder).files.list(pattern=pattern)
    except (OSError, local.LocalRefusal):
        return 0
    return max((_stamp(meta.modified) for meta in metas), default=0)


def _session_start_output(text: str) -> str:
    return json.dumps(
        {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
    )


def _read_stdin_json(limit: int = -1) -> dict[str, Any]:
    """The hook's stdin payload, or ``{}`` when there is none or it is not JSON."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        payload = json.loads(sys.stdin.read(limit) or "{}")
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _err(text: str) -> None:
    print(text, file=sys.stderr)


# ---------------------------------------------------------------------------
# memory symlinks
# ---------------------------------------------------------------------------


def broken_memory_links() -> list[tuple[Path, Path]]:
    """``(link, target)`` for each ``<claude projects>/<scope>/memory`` symlink that dangles."""
    try:
        projects = local.host_dir("claude_projects")
        base = projects.probe()
        if not base.is_dir:
            return []
        scopes = [name for name in projects.list(dirs=True) if not name.startswith(".")]
    except (OSError, local.LocalRefusal):
        return []
    broken: list[tuple[Path, Path]] = []
    for scope in scopes:
        link = base.resolved.joinpath(scope, "memory")
        found = local.probe(link)
        if found.is_symlink and not found.exists:
            broken.append((link, found.resolved))
    return broken


def memory_link_warning() -> str:
    """The broken-symlink warning, or ``""`` when every memory link resolves."""
    broken = broken_memory_links()
    if not broken:
        return ""
    lines = ["[Knowledge warning] Broken memory symlinks detected:"]
    lines += [f"  - {link} -> {target}" for link, target in broken]
    lines.append("Re-create them (see examples/claude-code/setup-symlinks.sh).")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# drift check
# ---------------------------------------------------------------------------


def _lock_holder_pid(lock_path: Path) -> int | None:
    """The PID recorded in the run lock *lock* (a file, or a directory holding ``pid``).

    Tolerant of shape: a ``pid: N`` / ``pid=N`` / ``"pid": N`` line, else a leading
    number. ``None`` when nothing parses; that never suppresses the drift warning.
    """
    lock = Path(lock_path)  # machine-local run lock: not a store path
    found = local.probe(lock)
    if not found.exists:
        return None
    try:
        if found.is_dir:
            raw = dir_view(lock).files.read("pid")
            digits = "".join(ch for ch in (raw or b"").decode("utf-8", "replace") if ch.isdigit())
            return int(digits[:12]) if digits else None
        raw = dir_view(lock.parent).files.read(lock.name)
    except (OSError, local.LocalRefusal, ValueError):
        return None
    text = (raw or b"").decode("utf-8", "replace")
    for line in text.splitlines():
        match = re.match(r'^\s*"?pid"?\s*[:=]\s*"?(\d+)', line)
        if match:
            return int(match.group(1))
    first = text.splitlines()[0] if text else ""
    digits = "".join(ch for ch in first if ch.isdigit())
    return int(digits[:12]) if digits else None


def _pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def drift_report(store: storage.StorageFacade | None = None) -> str:
    """The memory-drift warning for the knowledge store, or ``""`` when there is none.

    Strictly read-only: it never stages, commits or cleans anything, and the status
    read cannot refresh the index. A librarian run holding the knowledge root's run
    lock with a LIVE pid suppresses the report (mid-run dirt is expected); a lock
    whose holder is dead or unreadable does not, and is named in the report.
    """
    root = _knowledge_root() if store is None else store.directory()
    if not local.probe(root).is_dir:
        return ""
    lock = Path(
        os.environ.get("KNOWLEDGE_LOCK_PATH") or root.joinpath(".athenaeum.lock")
    ).expanduser()
    timeout = _env_int("KNOWLEDGE_DRIFT_TIMEOUT", 10)
    max_list = _env_int("KNOWLEDGE_DRIFT_MAX_LIST", 20)
    try:
        repo = repository(root)
    except (OSError, ValueError, local.LocalRefusal):
        return ""
    if repo is None:
        return ""

    lock_note = ""
    if local.probe(lock).exists:
        holder = _lock_holder_pid(lock)
        if _pid_alive(holder):
            return ""
        if holder is not None:
            lock_note = (
                f"A librarian lock is present but its holder (pid {holder}) is DEAD — the "
                "librarian looks wedged, which is exactly when this drift matters."
            )
        else:
            lock_note = (
                "A librarian lock is present but its holder PID could not be read — "
                "treating it as not-live."
            )

    scan = [rel for rel in DRIFT_PATHS if local.probe(root.joinpath(rel)).exists]
    if not scan:
        return ""
    try:
        entries = repo.status([root.joinpath(rel) for rel in scan], timeout=timeout or None)
    except Exception:  # noqa: BLE001 - a failed or timed-out scan is no report, never a failure
        return ""
    if not entries:
        return ""

    joined = " ".join(scan)
    lines = [
        f"[Knowledge warning] Memory drift: {len(entries)} file(s) under the knowledge "
        "store are not committed."
    ]
    for code, path in entries[:max_list]:
        lines.append(f"  {'untracked' if code == '??' else 'modified '}  {path}")
    if len(entries) > max_list:
        lines.append(f"  ... and {len(entries) - max_list} more")
    if lock_note:
        lines.append(f"  {lock_note}")
    lines += [
        "  The librarian normally sweeps these into its snapshot commit; it has not.",
        "  Review, then commit them yourself:",
        f"    git -C {root} status --short -- {joined}",
        f'    git -C {root} add -- {joined} && git -C {root} commit -m "memory: manual snapshot"',
        "  This guard is READ-ONLY: it has changed nothing, and it did not run the command above.",
    ]
    return "\n".join(lines)


def cmd_drift_check(_args: argparse.Namespace) -> int:
    report = drift_report()
    if report:
        _err(report)
    return 0


# ---------------------------------------------------------------------------
# sidecar
# ---------------------------------------------------------------------------


def sidecar_keywords(cwd: str) -> list[str]:
    """Keywords from *cwd*: its ``/``- and ``-``-separated segments, skip words and
    segments shorter than three characters dropped, the last five kept."""
    segments = [seg for seg in re.split(r"[/-]", cwd) if seg and seg not in SIDECAR_SKIP_WORDS]
    return [seg for seg in segments if len(seg) >= 3][-5:]


def _page_name(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("name:"):
            return line[len("name:") :].lstrip(" \t").replace('"', "").replace("'", "")
    return ""


def _page_summary(text: str) -> str:
    """The first non-heading, non-blank line after the THIRD ``---`` line.

    Ported as the reference hook behaves, including that it starts after the third
    ``---`` line rather than after the frontmatter, so a page with no later ``---``
    rule shows no summary.
    """
    dashes = 0
    started = False
    for line in text.splitlines():
        if line == "---":
            dashes += 1
            if dashes > 2:
                started = True
            continue
        if started and line and not line.startswith("#") and line.split():
            return line
    return ""


def sidecar_context(
    cwd: str | None = None,
    store: storage.StorageFacade | None = None,
    *,
    location: str | None = None,
) -> str:
    """The wiki-context block for the working directory, or ``""``.

    The store is *store*, or with none the configured knowledge root's store, opened
    from its settings (raises when they cannot be opened). The wiki is the folder
    ``KNOWLEDGE_WIKI_PATH`` names, or else the store's wiki folder; with a surface
    *location* it is that location's wiki folder.
    """
    if store is None:
        store = _open_store()
    if location is None:
        wiki = _wiki_root(store)
    else:
        wiki = store.directory("wiki", location=location)
    if not local.probe(wiki).is_dir:
        return ""
    where = cwd if cwd is not None else os.getcwd()
    keywords = sidecar_keywords(where)
    if not keywords:
        return ""
    pattern = re.compile("|".join(re.escape(k) for k in keywords), re.IGNORECASE)
    view = dir_view(wiki)
    matches: list[str] = []
    for meta in view.files.list(recursive=False, pattern="*.md"):
        name = meta.key.name
        if name.startswith("_"):
            continue
        raw = view.files.read(name)
        if raw is None:
            continue
        text = raw.decode("utf-8", "replace")
        if not pattern.search("\n".join(text.splitlines()[:SIDECAR_HEAD_LINES])):
            continue
        page = _page_name(text)
        if not page:
            continue
        summary = _page_summary(text)
        matches.append(f"  - {page}: {summary}" if summary else f"  - {page}")
        if len(matches) >= SIDECAR_MAX_RESULTS:
            break
    if not matches:
        return ""
    project = Path(where).name
    return "\n".join(
        [
            f"[Knowledge context for {project}]",
            "Relevant wiki pages (use `recall` MCP tool for details):",
            *matches,
        ]
    )


def cmd_sidecar(_args: argparse.Namespace) -> int:
    warning = memory_link_warning()
    try:
        store = _open_store()
    except Exception as exc:  # noqa: BLE001 -- skip, say why on stdout, exit 0
        print(_store_failure("wiki context", exc, warning))
        return 0
    parts = [warning, sidecar_context(store=store)]
    text = "\n".join(part for part in parts if part)
    if text:
        print(_session_start_output(text))
    return 0


def cmd_precompact(_args: argparse.Namespace) -> int:
    print(json.dumps({"systemMessage": PRECOMPACT_MESSAGE}))
    return 0


# ---------------------------------------------------------------------------
# index check
# ---------------------------------------------------------------------------


def _parse_env(data: bytes | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (data or b"").decode("utf-8", "replace").splitlines():
        key, sep, value = line.partition("=")
        if sep and key and not key.startswith("#"):
            out[key.strip()] = value
    return out


def _config_lines(store: storage.StorageFacade) -> list[str]:
    """``AUTO_RECALL`` / ``SEARCH_BACKEND`` / ``VECTOR_PROVIDER`` from ``athenaeum.yaml``.

    The defaults (``true`` / ``fts5`` / ``chromadb``) stand when the config cannot be read.
    """
    knowledge_dir = store.directory()
    auto_recall, backend, provider = "true", "fts5", "chromadb"
    try:
        from athenaeum.config import resolve_auto_recall
        from athenaeum.storage import load_config

        cfg = load_config(knowledge_dir)
        auto_recall = str(resolve_auto_recall(cfg)).lower()
        backend = str(cfg.get("search_backend", "fts5"))
        vector = cfg.get("vector")
        if isinstance(vector, dict):
            provider = str(vector.get("provider", "chromadb"))
    except Exception:  # noqa: BLE001 - an unreadable config keeps the defaults
        pass
    return [
        f"AUTO_RECALL={auto_recall}",
        f"SEARCH_BACKEND={backend}",
        f"VECTOR_PROVIDER={provider}",
    ]


_KEYCHAIN_READ_TIMEOUT_SEC = 5


def _op_token_from_keychain(runner: Callable[..., Any] = local.run) -> None:
    """Load ``OP_SERVICE_ACCOUNT_TOKEN`` from the macOS keychain before any ``op read``.

    The read shells out to ``/usr/bin/security`` (a short timeout bounds it) rather
    than going through a keyring library, so an unattended session never blocks on
    a keychain prompt owned by another binary. Any failure -- a non-macOS host, a
    missing binary, a non-zero exit, a timeout, an empty value -- yields no token and
    leaves the environment untouched.

    Read only when ``ATHENAEUM_OP_TOKEN_KEYCHAIN_SERVICE`` names the keychain item
    (account ``ATHENAEUM_OP_TOKEN_KEYCHAIN_ACCOUNT``, default
    ``service-account-token``). A non-empty keychain value wins over an inherited one
    unless ``OP_TOKEN_PREFER_ENV=1`` and a token is already set.
    """
    service = os.environ.get("ATHENAEUM_OP_TOKEN_KEYCHAIN_SERVICE", "")
    if not service:
        return
    if env_bool("OP_TOKEN_PREFER_ENV", False) and os.environ.get("OP_SERVICE_ACCOUNT_TOKEN"):
        _err(
            "OP_TOKEN_PREFER_ENV=1: keeping inherited OP_SERVICE_ACCOUNT_TOKEN, "
            "skipping keychain read"
        )
        return
    account = os.environ.get("ATHENAEUM_OP_TOKEN_KEYCHAIN_ACCOUNT") or "service-account-token"
    if sys.platform != "darwin":
        return
    try:
        done = runner(
            ["/usr/bin/security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True,
            text=True,
            timeout=_KEYCHAIN_READ_TIMEOUT_SEC,
            check=False,
        )
        token = (done.stdout or "").strip() if done.returncode == 0 else ""
    except Exception:  # noqa: BLE001 - no keychain is no token, never a failure
        return
    if token:
        os.environ["OP_SERVICE_ACCOUNT_TOKEN"] = token


def op_read(
    reference: str,
    *,
    runner: Callable[..., Any] = local.run,
    sleep: Callable[[float], None] = time.sleep,
) -> str | None:
    """``op read <reference>``, bounded and non-interactive; ``None`` on any failure.

    Refused at once without ``OP_SERVICE_ACCOUNT_TOKEN`` (an interactive ``op`` would
    hang a session start). Each call is bounded by ``OP_READ_TIMEOUT_SEC`` (default
    15); a rate-limited call is retried up to ``OP_RATE_LIMIT_MAX_RETRIES`` times
    (default 3) with a doubling delay from ``OP_RATE_LIMIT_BASE_DELAY_SEC`` (default 2).
    """
    if not os.environ.get("OP_SERVICE_ACCOUNT_TOKEN"):
        return None
    timeout = _env_int("OP_READ_TIMEOUT_SEC", 15) or 15
    retries = _env_int("OP_RATE_LIMIT_MAX_RETRIES", 3)
    delay = _env_int("OP_RATE_LIMIT_BASE_DELAY_SEC", 2)
    env = dict(os.environ)
    env.setdefault("OP_LOAD_DESKTOP_APP_SETTINGS", "false")
    env.setdefault("OP_BIOMETRIC_UNLOCK_ENABLED", "false")
    for attempt in range(retries + 1):
        try:
            done = runner(
                ["op", "read", reference],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                check=False,
            )
        except Exception:  # noqa: BLE001 - a timeout or a missing op is no credential
            return None
        if done.returncode == 0:
            value = (done.stdout or "").rstrip("\n")
            return value or None
        if _OP_RATE_LIMIT_ANCHOR not in (done.stderr or "") or attempt == retries:
            return None
        sleep(delay * (2**attempt))
    return None


def write_config_env(store: storage.StorageFacade, cache_dir: Path) -> dict[str, str]:
    """Rewrite the cache ``config.env`` and return what it now holds.

    Credential lines already in the file survive the rewrite; a credential missing
    from the environment is fetched from 1Password (its reference in the variable
    :data:`CREDENTIALS` names) and replaces the cached line. No value is printed.
    """
    secret = local.secret("config_env", cache_dir=cache_dir)
    cached = _parse_env(secret.read())
    creds = {name: cached[name] for name, _ in CREDENTIALS if cached.get(name)}
    missing = [(name, ref_var) for name, ref_var in CREDENTIALS if not os.environ.get(name)]
    if missing and local.which("op"):
        _op_token_from_keychain()
        for name, ref_var in missing:
            reference = os.environ.get(ref_var, "")
            if not reference:
                continue
            value = op_read(reference)
            if value:
                creds[name] = value
    lines = _config_lines(store)
    lines += [f"{name}={creds[name]}" for name, _ in CREDENTIALS if name in creds]
    secret.write(("\n".join(lines) + "\n").encode("utf-8"))
    return _parse_env(secret.read())


def write_stopwords_cache(cache_dir: Path) -> None:
    """Cache :data:`athenaeum.search.STOPWORDS` (one per line) for the per-turn hook."""
    try:
        from athenaeum.search import STOPWORDS

        if STOPWORDS:
            local.text("stopwords_cache", cache_dir=cache_dir).write("\n".join(STOPWORDS) + "\n")
    except Exception:  # noqa: BLE001 - the per-turn hook keeps its own minimum list
        pass


def _index_mtime(backend: str, cache_dir: Path) -> int:
    if backend != "vector":
        return _mtime(_cache_path("wiki_index", cache_dir))
    # Only a successful build writes this; the index files are also touched by
    # a failed one. 0 when no build has recorded one.
    return int(vector_built_at(cache_dir) or 0)


def index_page_count(backend: str, cache_dir: Path) -> str:
    """The number of pages in the index, or ``"?"`` when it cannot be read."""
    try:
        if backend == "vector":
            from athenaeum.search import vector_index_count

            count = vector_index_count(cache_dir)
            return "?" if count is None else str(count)
        conn = local.sqlite("wiki_index", cache_dir=cache_dir, read_only=True)
        try:
            return str(conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0])
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - a count is decoration
        return "?"


def _index_present(backend: str, cache_dir: Path) -> bool:
    if backend == "vector":
        return local.dir_info("wiki_vectors", cache_dir=cache_dir).exists
    return local.probe(_cache_path("wiki_index", cache_dir)).exists


def _self_argv(*args: str) -> list[str]:
    return [sys.executable, "-m", "athenaeum.claude_code_lifecycle", *args]


def spawn_rebuild(*args: str) -> None:
    """Start the ``rebuild`` worker detached; it outlives this process."""
    local.spawn(_self_argv("rebuild", *args), detach=True)


def index_freshness(store: storage.StorageFacade, cache_dir: Path, backend: str) -> list[str]:
    """The freshness notices; starts a background build when there is no index."""
    if not _index_present(backend, cache_dir):
        spawn_rebuild()
        return [
            f"[Knowledge] No {backend} index found — building in background. "
            "Recall unavailable this session."
        ]
    stale_after = _env_int("KNOWLEDGE_STALE_SECONDS", 86400)
    idx_mtime = _index_mtime(backend, cache_dir)
    wiki_mtime = _newest_mtime(store, "*.md", override=os.environ.get("KNOWLEDGE_WIKI_PATH"))
    age = int(time.time()) - idx_mtime
    label = {"fts5": "FTS5", "vector": "Vector"}.get(backend, backend)
    count = index_page_count(backend, cache_dir)
    notes = [
        f"[Knowledge] {label} index present (count unavailable)"
        if count == "?"
        else f"[Knowledge] {label} index: {count} wiki pages"
    ]
    if backend == "vector" and _refresh_failed(cache_dir):
        notes.append(
            "[Knowledge] The last vector index refresh failed — the next rebuild retries; "
            "see `athenaeum doctor`."
        )
    if not idx_mtime:
        notes.append("[Knowledge] No successful index build is on record.")
    elif age > stale_after:
        notes.append(
            f"[Knowledge] Index is {age // 3600}h old — run `athenaeum reindex` "
            "or wait for session-close rebuild."
        )
    elif wiki_mtime > idx_mtime:
        notes.append(
            "[Knowledge] Wiki has been updated since last rebuild — "
            "session-close hook will refresh."
        )
    return notes


def _refresh_failed(cache_dir: Path) -> bool:
    # A build that indexed but could not record it is not retried: see
    # `record_unrecorded_build`.
    return any(
        row["event"] == "vector_refresh_failed" and "indexed_at" not in row
        for row in unresolved_vector_failures(cache_dir)
    )


def raw_path_refusal() -> str | None:
    """Why ``KNOWLEDGE_RAW_PATH`` is refused for the rebuild worker, or ``None`` (athenaeum#3919).

    The rule and message are :func:`athenaeum._cli_shared.raw_root_refusal`'s, the ones
    ``Rebuild`` applies; ``None`` when the variable is unset.
    """
    raw = os.environ.get("KNOWLEDGE_RAW_PATH")
    if not raw:
        return None
    from athenaeum._cli_shared import raw_root_refusal

    return raw_root_refusal("`rebuild` KNOWLEDGE_RAW_PATH", Path(raw), _knowledge_root())


#: Seconds session start waits for the decision log's lock, and for its own stdin.
_NOTICE_WAIT_SEC = 1
#: The most of a hook payload session start reads.
_PAYLOAD_LIMIT = 1 << 20


def _starts_a_session() -> bool:
    """Whether this SessionStart is a new session: not a resume, a compaction or a clear.

    A payload that does not arrive in time counts as a new session.
    """
    from athenaeum.claude_code_adapter import _HookTimeoutExceeded, _run_within_timeout

    try:
        payload = _run_within_timeout(_NOTICE_WAIT_SEC, _read_stdin_json, _PAYLOAD_LIMIT)
    except _HookTimeoutExceeded:
        return True
    return payload.get("source") not in ("resume", "compact", "clear")


def access_log_warning() -> str:
    """Why the access decision log needs attention, or ``""``.

    A hook's stderr is discarded, so the warning the log raises there never reaches
    the session. Reads the head record and the rows after it, not the whole chain,
    and never raises: a session starts whatever the log is like. The status takes the
    log's lock, so it waits a second for it and says nothing when another process still
    holds it.
    """
    try:
        from athenaeum.access import log_status
        from athenaeum.claude_code_adapter import _HookTimeoutExceeded, _run_within_timeout

        cache_dir = _cache_dir()
        try:
            status = _run_within_timeout(_NOTICE_WAIT_SEC, log_status, cache_dir=cache_dir)
        except _HookTimeoutExceeded:
            return ""
        if status.torn and status.state != "broken":
            return (
                "athenaeum: the access decision log holds a torn line: a write was cut "
                "off. Your local work goes on; run `athenaeum access log reseal` to see "
                "the repair."
            )
        if status.state == "sealed":
            led = local.ledger("access_decision_log", cache_dir=cache_dir, key="main")
            # ``size`` first: a log that was never written is not created here.
            if not led.size() or led.ensure_writable():
                return ""
            problem = "cannot be written"
        elif status.state == "unsealed":
            problem = "is unsealed"
        elif status.state == "broken":
            problem = "is not recording" if status.refuses else "is damaged but still recording"
        else:  # busy: another process holds the lock
            return ""
    except Exception:  # noqa: BLE001 -- a notice must never stop a session
        return ""
    return (
        f"athenaeum: the access decision log {problem}. Your local work goes on; run "
        "`athenaeum access log verify` to see what is wrong."
    )


def config_file_warning() -> str:
    """Why the store's ``athenaeum.yaml`` cannot be used, or ``""``.

    The store still opens on the default settings for reading, so without this a
    session hears nothing while every compile and every save is refused.
    """
    try:
        storage.require_usable_config_file(_knowledge_root())
    except storage.StorageConfigError as exc:
        return (
            f"athenaeum: {exc}. Nothing is compiled, written to the store or committed "
            "until it is fixed; run `athenaeum doctor`."
        )
    notes = storage.settings_notes(_knowledge_root())
    return "\n".join(f"athenaeum: {note}." for note in notes)


def cmd_index_check(_args: argparse.Namespace) -> int:
    warning = memory_link_warning()
    try:
        store = _open_store()
    except Exception as exc:  # noqa: BLE001 -- skip, say why on stdout, exit 0
        print(_store_failure("index check", exc, warning))
        return 0
    notice = "\n".join(filter(None, (config_file_warning(), access_log_warning())))
    # SessionStart also fires on resume, compaction and clear: once is enough.
    if notice and _starts_a_session():
        from athenaeum.claude_code_adapter import store_failure_output

        print(store_failure_output(notice, warning or None, "SessionStart"))
    elif warning:
        print(_session_start_output(warning))
    report = drift_report(store)
    if report:
        _err(report)
    refused = raw_path_refusal()
    if refused is not None:
        # The rebuild worker runs detached with its output discarded, so this hook's
        # stderr is where the operator sees why the index is not being rebuilt.
        _err(f"[Knowledge] error: {refused} The index rebuild refuses to run until it is fixed.")
        return 0
    if not local.probe(_wiki_root(store)).is_dir:
        return 0
    cache_dir = _cache_dir()
    local.ensure_cache_root(cache_dir)
    config = write_config_env(store, cache_dir)
    write_stopwords_cache(cache_dir)
    backend = config.get("SEARCH_BACKEND") or "fts5"
    for note in index_freshness(store, cache_dir, backend):
        _err(note)
    return 0


def cmd_session_end(_args: argparse.Namespace) -> int:
    """Start the rebuild worker for the ending session and return at once.

    The session id names the session for reference determination only; it does not
    narrow the ingest, which still compiles every raw file new since the last one.
    """
    payload = _read_stdin_json()
    try:
        # athenaeum#3919: the worker opens the same store with its output discarded,
        # so a config that cannot be opened is reported here, where it is seen.
        _open_store()
    except Exception as exc:  # noqa: BLE001 -- skip, say why on stdout, exit 0
        from athenaeum.claude_code_adapter import store_failure_message

        print(json.dumps({"systemMessage": store_failure_message("session-end processing", exc)}))
        return 0
    session = payload.get("session_id")
    extra = ["--references-session", session] if isinstance(session, str) and session else []
    spawn_rebuild(*extra)
    return 0


# ---------------------------------------------------------------------------
# rebuild worker
# ---------------------------------------------------------------------------


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lock_refused(out: str) -> bool:
    """Whether a command that exited 75 did so because it could not take the run lock."""
    return _LOCK_REFUSED.search(out) is not None


def _timeout_line(bound: int, rc: int) -> str:
    return (
        f"[{_utc()}] rebuild: TIMEOUT after {bound}s (rc={rc}) — HARD KILL, aborted, "
        "index left unchanged"
    )


class Rebuild:
    """One run of the out-of-band ingest + reindex (the ``rebuild`` subcommand)."""

    def __init__(
        self,
        *,
        force: bool,
        session: str,
        references_session: str,
        store: storage.StorageFacade,
        cache_dir: Path,
        runner: Callable[..., Any] = local.run,
    ) -> None:
        root = store.directory()
        self.store = store
        self.force = force
        self.session = session
        self.references_session = references_session or session
        self.knowledge_root = root
        self.wiki_root = _wiki_root(store)
        raw = os.environ.get("KNOWLEDGE_RAW_PATH")
        if raw:
            # athenaeum#3919: a store owns its raw intake; the same rule as ``--raw-root``.
            from athenaeum._cli_shared import checked_raw_root

            checked_raw_root("`rebuild` KNOWLEDGE_RAW_PATH", Path(raw), root)
        self.raw_root = Path(raw).expanduser() if raw else root.joinpath("raw")
        self.cache_dir = cache_dir
        self.timeout = _env_int("KNOWLEDGE_REBUILD_TIMEOUT", 900)
        self.references_timeout = _env_int("KNOWLEDGE_REFERENCES_TIMEOUT", 120)
        self.runner = runner
        self.log_text = local.text("rebuild_log", cache_dir=cache_dir)
        self.ingest_degraded = False
        self.compile_off = False

    # -- logging ------------------------------------------------------------

    def log(self, message: str) -> None:
        self.log_text.append_line(f"[{_utc()}] rebuild: {message}")

    def raw_log(self, text: str) -> None:
        for line in text.rstrip("\n").splitlines():
            self.log_text.append_line(line)

    def rotate_log(self) -> None:
        """Move an oversized ``rebuild.log`` to ``rebuild.log.1`` before this run writes."""
        limit = _env_int("KNOWLEDGE_REBUILD_LOG_MAX_BYTES", 10485760)
        size = local.probe(_cache_path("rebuild_log", self.cache_dir)).size or 0
        if size <= limit:
            return
        try:
            previous = local.text("rebuild_log_previous", cache_dir=self.cache_dir)
            previous.write(self.log_text.read() or "")
            self.log_text.delete()
        except Exception:  # noqa: BLE001 - rotation failure is logged, never fatal
            self.log(
                f"log rotation failed (size={size} exceeds max={limit}) — "
                "continuing without rotation"
            )
            return
        self.log(
            f"rotated rebuild.log (was {size} bytes, max {limit}) — "
            "previous log kept at rebuild.log.1"
        )

    # -- running athenaeum --------------------------------------------------

    def athenaeum_argv(self) -> list[str]:
        explicit = os.environ.get("ATHENAEUM_BIN")
        if explicit:
            return [explicit]
        python = os.environ.get("ATHENAEUM_PYTHON") or sys.executable
        script = Path(python).parent.joinpath("athenaeum")
        if local.probe(script).is_file:
            return [str(script)]
        return [python, "-c", "from athenaeum.cli import main; raise SystemExit(main())"]

    def run(self, args: Sequence[str], bound: int) -> tuple[int, str]:
        """``athenaeum <args>`` under *bound* seconds; ``(returncode, stdout+stderr)``.

        A kill at the bound is returned as 124 with a TIMEOUT line; 75 as athenaeum's
        graceful internal-deadline stop gets its own line (75 is also a refused run lock).
        """
        try:
            done = self.runner(
                [*self.athenaeum_argv(), *args],
                capture_output=True,
                text=True,
                timeout=bound or None,
                check=False,
            )
        except local.TimeoutExpired:
            return EXIT_EXTERNAL_KILL, _timeout_line(bound, EXIT_EXTERNAL_KILL)
        out = (done.stdout or "") + (done.stderr or "")
        if done.returncode in _HARD_KILL_CODES:
            out += "\n" + _timeout_line(bound, done.returncode)
        elif done.returncode == EXIT_GRACEFUL_PARTIAL and not _lock_refused(out):
            out += (
                f"\n[{_utc()}] rebuild: resumable-partial (rc=75) — partial progress "
                "committed, next tick resumes"
            )
        return done.returncode, out

    def common(self) -> list[str]:
        return ["--path", str(self.knowledge_root), "--cache-dir", str(self.cache_dir)]

    # -- stages -------------------------------------------------------------

    def reference_determination(self) -> None:
        """Always runs, above every gate and without the lock; never fatal."""
        sid = self.references_session
        if not sid:
            self.log(
                "reference determination skipped — no session id (pass --references-session <id> "
                "or set $KNOWLEDGE_REFERENCES_SESSION_ID; the SessionEnd hook supplies it)"
            )
            return
        rc, out = self.run(
            ["session-end", "--references-only", sid, *self.common()], self.references_timeout
        )
        line = " ".join(out.split())[:1000]
        if rc == 0:
            self.log(f"reference determination ran for session {sid} (rc=0): {line}")
        elif "unrecognized arguments" in out:
            self.log(
                f"WARN: reference determination UNSUPPORTED for session {sid} (rc={rc}) — this "
                f"athenaeum has no `session-end --references-only`; non-fatal: {line}"
            )
        else:
            self.log(
                f"WARN: reference determination FAILED for session {sid} (rc={rc}) — non-fatal, "
                f"the rest of this run continues: {line}"
            )

    def corpus_newest(self) -> int:
        newest = _newest_mtime(
            self.store, "*.md", override=os.environ.get("KNOWLEDGE_WIKI_PATH")
        )
        if local.probe(self.raw_root).is_dir:
            raw_override = os.environ.get("KNOWLEDGE_RAW_PATH")
            newest = max(newest, _newest_mtime(self.store, namespace="raw", override=raw_override))
        return newest

    def backend(self) -> str:
        config = _parse_env(local.secret("config_env", cache_dir=self.cache_dir).read())
        key = config.get("ANTHROPIC_API_KEY")
        if key and not os.environ.get("ANTHROPIC_API_KEY"):
            os.environ["ANTHROPIC_API_KEY"] = key
        return config.get("SEARCH_BACKEND") or "fts5"

    def index_present(self, backend: str) -> bool:
        return _index_present(backend, self.cache_dir)

    def change_gate(self, backend: str) -> bool:
        """Whether to rebuild. Skips an idle trigger before the lock is touched."""
        if self.force:
            self.log("force flag set — bypassing change-gate")
            return True
        from athenaeum.search import fts5_behind_vector

        stamp = _cache_path("rebuild_stamp", self.cache_dir)
        last = _mtime(stamp)
        corpus = self.corpus_newest()
        if not self.index_present(backend):
            self.log(f"no existing {backend} index — building")
        elif last == 0:
            self.log("no prior successful-build stamp — building")
        elif backend == "vector" and _refresh_failed(self.cache_dir):
            self.log("the last vector index refresh failed — rebuilding")
        elif backend == "vector" and (behind := fts5_behind_vector(self.cache_dir)):
            self.log(f"{behind} — rebuilding")
        elif corpus <= last:
            self.log(
                f"no corpus change since last build (corpus={corpus} <= build={last}), skipping"
            )
            return False
        else:
            self.log(f"corpus changed (corpus={corpus} > build={last}) — rebuilding")
        return True

    def ingest(self) -> bool:
        """``athenaeum session-end``, degrading to ``reindex`` on failure.

        Returns whether a reindex ran. Raises :class:`RebuildAborted` when the reindex
        fallback itself fails. Sets :attr:`ingest_degraded` on a real ingest failure
        or a refused run lock (not on the graceful rc 75): it holds the success stamp back.
        """
        args = ["session-end", *self.common()]
        if self.force:
            args.append("--full")
        if self.session:
            args += ["--session", self.session]
        rc, out = self.run(args, self.timeout)
        self.raw_log(out)
        if rc == 0:
            self.compile_off = re.search(r'"reason":\s*"disabled"', out) is not None
            return re.search(r'"reindexed":\s*true', out) is not None
        if rc == EXIT_GRACEFUL_PARTIAL and _lock_refused(out):
            self.ingest_degraded = True  # nothing ran: no success stamp, the next trigger retries
            self.raw_log(
                f"[{_utc()}] rebuild: session-end did not run (rc=75) — another athenaeum "
                "process holds the run lock (named above); trying the index alone"
            )
        elif rc == EXIT_GRACEFUL_PARTIAL:
            self.raw_log(
                f"[{_utc()}] rebuild: session-end resumable-partial (rc=75) — partial progress "
                "committed, next tick resumes; refreshing index for what compiled so far"
            )
        else:
            self.ingest_degraded = True
            self.raw_log(
                f"[{_utc()}] rebuild: session-end failed (rc={rc}) — degrading to reindex-only "
                "(nightly librarian still compiles the raw)"
            )
        fallback = ["reindex", *self.common()]
        if self.force:
            fallback.append("--full")
        rc, out = self.run(fallback, self.timeout)
        self.raw_log(out)
        if rc != 0:
            raise RebuildAborted(f"reindex fallback failed (rc={rc})")
        return True

    def retry_vector_refresh(self) -> None:
        """Reindex to settle a failed refresh ``session-end`` saw no reason to
        redo (an edit since reverted leaves nothing to reindex)."""
        rc, out = self.run(["reindex", *self.common()], self.timeout)
        self.raw_log(out)
        if rc != 0:
            raise RebuildAborted(f"vector refresh retry failed (rc={rc})")

    def refresh_fts5_while_compile_is_off(self) -> None:
        """``session-end`` did nothing: keep at least names and words current."""
        rc, out = self.run(["reindex", "--backend", "fts5", *self.common()], self.timeout)
        self.raw_log(out)
        if rc != 0:
            raise RebuildAborted(f"fts5 refresh failed (rc={rc})")

    def execute(self) -> int:
        """The whole run. 0 for a clean run or a skip, 1 when the rebuild aborted."""
        if not local.probe(self.wiki_root).is_dir:
            return 0
        local.ensure_cache_root(self.cache_dir)
        self.rotate_log()
        backend = self.backend()
        self.reference_determination()
        if not self.change_gate(backend):
            return 0
        lock = RebuildLock(self.cache_dir, self.log)
        if not lock.acquire():
            return 0
        try:
            self.raw_log(
                f"[{_utc()}] rebuild: start backend={backend} force={str(self.force).lower()} "
                f"session={self.session or 'none'} "
                f"key={'yes' if os.environ.get('ANTHROPIC_API_KEY') else 'no'} "
                f"timeout={self.timeout}s"
            )
            started = time.monotonic()
            did_reindex = self.ingest()
            if backend == "vector" and not did_reindex and _refresh_failed(self.cache_dir):
                self.retry_vector_refresh()
            if backend == "vector" and self.compile_off:
                self.refresh_fts5_while_compile_is_off()
            self.raw_log(f"[{_utc()}] rebuild: done duration={int(time.monotonic() - started)}s")
        except RebuildAborted as exc:
            self.log(f"aborted: {exc} — stamp NOT advanced, next trigger retries")
            return 1
        finally:
            lock.release()
        if self.ingest_degraded:
            self.log("ingest degraded this run — stamp NOT advanced, next trigger retries ingest")
        else:
            local.text("rebuild_stamp", cache_dir=self.cache_dir).write(f"{_utc()}\n")
            self.log(f"stamp advanced ({_mtime(_cache_path('rebuild_stamp', self.cache_dir))})")
        return 0


class RebuildAborted(Exception):
    """A rebuild step failed; the success stamp is not advanced."""


class RebuildLock:
    """The single-flight lock: ``rebuild.lock/pid`` (and ``pgid``) in the cache.

    The ``pid`` file is created exclusively, so one worker wins. A contender whose
    recorded holder is alive skips; a dead holder's lock is reclaimed at once, after
    reaping what it left behind (its pid, and its process group when the dead holder
    led a group of its own that is not this process's).
    """

    def __init__(self, cache_dir: Path, log: Callable[[str], None]) -> None:
        self.area = local.area("rebuild_lock", cache_dir=cache_dir)
        self.log = log
        self.held = False

    def _read(self, name: str) -> int | None:
        try:
            if not self.area.present(name):
                return None
            digits = "".join(
                ch for ch in self.area.read(name).decode("utf-8", "replace") if ch.isdigit()
            )
        except (OSError, local.LocalRefusal):
            return None
        return int(digits) if digits else None

    def _claim(self) -> bool:
        try:
            self.area.put("pid", f"{os.getpid()}\n".encode(), create_only=True)
        except local.VersionConflict:
            return False
        self.area.put("pgid", f"{os.getpgid(0)}\n".encode())
        self.held = True
        return True

    def _reap(self, pid: int | None, pgid: int | None) -> None:
        if _pid_alive(pid):
            self.log(f"reaping still-present recorded pid={pid}")
            try:
                os.kill(pid, signal.SIGTERM)  # type: ignore[arg-type]
            except OSError:
                pass
        if pgid is not None and pid == pgid and pgid != os.getpgid(0):
            try:
                os.killpg(pgid, 0)
            except OSError:
                return
            self.log(f"reaping orphaned process group pgid={pgid}")
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass

    def acquire(self) -> bool:
        if self._claim():
            return True
        pid, pgid = self._read("pid"), self._read("pgid")
        if _pid_alive(pid):
            self.log(f"another rebuild in progress (pid={pid} alive), skipping")
            return False
        self.log(f"reclaiming lock (recorded pid={pid if pid is not None else 'none'} dead/absent)")
        self._reap(pid, pgid)
        # Clear the dead claim only if it is still the one read above: a contender
        # that reclaimed first has written its own live pid, which must stay.
        if self._read("pid") != pid:
            self.log("lost reclaim race — another rebuild took the lock, skipping")
            return False
        self.area.delete("pid")
        self.area.delete("pgid")
        if self._claim():
            return True
        self.log("lost reclaim race — another rebuild took the lock, skipping")
        return False

    def release(self) -> None:
        if self.held:
            self.area.delete("pgid")
            self.area.delete("pid")
            self.held = False


def cmd_rebuild(args: argparse.Namespace) -> int:
    if env_bool("KNOWLEDGE_REBUILD_SETSID", False):
        try:
            os.setsid()
        except OSError:
            pass
    session = (
        args.session
        or os.environ.get("KNOWLEDGE_SESSION_ID")
        or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    )
    references = args.references_session or os.environ.get("KNOWLEDGE_REFERENCES_SESSION_ID", "")
    from athenaeum._cli_shared import RawRootOutsideStore

    try:
        store = _open_store()
    except (RawRootOutsideStore, storage.StorageConfigError) as exc:
        return _refuse_rebuild(str(exc))
    except Exception as exc:  # noqa: BLE001 -- any open failure is refused in the log
        reason = " ".join(str(exc).split()) or type(exc).__name__
        return _refuse_rebuild(f"knowledge store could not be opened: {reason}")
    try:
        run = Rebuild(
            force=args.force,
            session=session,
            references_session=references,
            store=store,
            cache_dir=_cache_dir(),
        )
    except (RawRootOutsideStore, storage.StorageConfigError) as exc:
        return _refuse_rebuild(str(exc))
    return run.execute()


def _refuse_rebuild(reason: str) -> int:
    """Refuse the rebuild worker's run: *reason* on stderr and in the rebuild log, exit 1."""
    print(f"error: {reason}", file=sys.stderr)
    # The worker is spawned detached with its output discarded: the log is the
    # only place this refusal can be read afterwards.
    cache_dir = _cache_dir()
    local.ensure_cache_root(cache_dir)
    local.text("rebuild_log", cache_dir=cache_dir).append_line(
        f"[{_utc()}] rebuild: REFUSED: {reason}"
    )
    return 1


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

_COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "index-check": cmd_index_check,
    "drift-check": cmd_drift_check,
    "sidecar": cmd_sidecar,
    "precompact": cmd_precompact,
    "session-end": cmd_session_end,
    "rebuild": cmd_rebuild,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="athenaeum-claude-lifecycle",
        description="athenaeum's Claude Code SessionStart, SessionEnd and PreCompact hooks.",
    )
    sub = parser.add_subparsers(dest="hook", required=True)
    sub.add_parser("index-check", help="SessionStart: index freshness, config.env, credentials.")
    sub.add_parser("drift-check", help="SessionStart: report memory files not committed to git.")
    sub.add_parser("sidecar", help="SessionStart: wiki pages relevant to the working directory.")
    sub.add_parser("precompact", help="PreCompact: remind the model to save observations.")
    sub.add_parser("session-end", help="SessionEnd: start a detached ingest + index rebuild.")
    rebuild = sub.add_parser("rebuild", help="The ingest + index rebuild worker.")
    rebuild.add_argument(
        "--force", action="store_true", help="Bypass the change-gate; full ingest and reindex."
    )
    rebuild.add_argument("--session", default="", help="Scope the ingest to one session id.")
    rebuild.add_argument(
        "--references-session", default="", help="Session id for reference determination."
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one hook as the system caller ``hook``. Hooks other than ``rebuild`` always return 0."""
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    command = _COMMANDS[args.hook]
    with acting_as(RequestContext.system("hook")):
        if args.hook == "rebuild":
            return command(args)
        try:
            return command(args)
        except Exception:  # noqa: BLE001 - a hook never fails a session over an advisory
            return 0


if __name__ == "__main__":
    sys.exit(main())
