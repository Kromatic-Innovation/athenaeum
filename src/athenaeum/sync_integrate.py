# SPDX-License-Identifier: Apache-2.0
"""Integrate mode for the pages repository (athenaeum#2935, slice S7 of the sync design).

Sections 3.3, 4, 5 and 6.3 of ``docs/design/federation-multi-writer-sync.md``.

A store declares ``sync.mode: integrate`` in its ``_store/access.yaml``; one
install may narrow that locally (``sync_mode: fast_forward``) and may never
widen it. :func:`resolve_sync_mode` is the whole rule. For a repository in
integrate mode the run does:

* the repository lease (:mod:`athenaeum.storage.sync_lease`), taken by
  :func:`sync_before_compile` and dropped by :func:`push_after_compile`;
* :func:`sync_before_compile` -- snapshot uncommitted work as a local commit,
  fetch, then integrate (step 2 to 4 of section 4);
* the normal compile, which commits as today;
* :func:`push_after_compile` -- push without force; on a rejection fetch,
  integrate and push again, at most three attempts with a short random wait
  between them (step 6 and 7). After the last the commits stay local and the
  outcome is ``push: failed, reason: contended``.

:func:`integrate_remote` is section 4.1. Nothing is rebased: the result is one
merge commit with two parents, built by the store seam
(:func:`athenaeum.storage.backends.git.write_merge_commit`) all-or-nothing. A path changed on
one side only takes that side. A path changed on both sides is merged by its
kind (section 5): a page by :func:`athenaeum.page_merge.merge_page`, the pending
merges list by :func:`athenaeum.record_merge.merge_records`, a regenerated file
by taking the remote side (the compile regenerates it), and **everything else
keeps the remote version and is reported held** -- every file under ``_store/``
(but the settings record, athenaeum#4552, which keeps the names of both sides)
and any path nothing has a rule for. The record of notes under way
(:mod:`athenaeum.note_progress`) keeps the entries of both sides. A contested page
unit also keeps the remote value (``merge_page`` does that). Nothing here calls a model. The held
list is returned and written into the merge commit (section 6.3), and each held
*page* is filed as a ``held-page`` decision in the owning store's queue
(athenaeum#2995, :func:`make_held_filer`) before that commit is written, so its
``Athenaeum-Page`` line can carry the decision id. A person's answer is applied
as an ordinary new commit by :func:`answer_held_decision`.

Before the merge commit is written (section 4.3), every page changed on both
sides is checked: frontmatter parses with ``uid``, ``type`` and ``name``, no
conflict marker, and no link from a more widely shared surface to a more
private one. A page that fails is held and keeps the remote version. One uid on
two of the pages either side changed is handled by section 7.4
(athenaeum#2996): added on both sides with the same ``type`` and normalised ``name``
it is one page merged against an empty ancestor; with a different ``type`` or ``name``
it is a collision and the local, unpublished page is re-minted (new 16-hex uid from
:func:`athenaeum.models.generate_uid`, file renamed, references made in the same
unpublished commits rewritten) and recorded as ``Athenaeum-Uid-Reminted``. Any other
shape (the uid is already in the common ancestor, or more than two pages carry it)
still blocks the integrate and nothing is merged or pushed.

The merge commit message carries ``Athenaeum-Sync: 1`` and one
``Athenaeum-Page:`` line per page changed on both sides, with git blob ids and
reason codes only. No page text and no path is written into it.

Layering: L4. Imports the store seam (:mod:`athenaeum.storage.filestore`), the pure merges
(:mod:`athenaeum.page_merge`, :mod:`athenaeum.record_merge`), the declaration
(:mod:`athenaeum.store_access`) and the link rule
(:mod:`athenaeum.store_boundary`, :mod:`athenaeum.store_links`) and the per-store
decision queue (:mod:`athenaeum.store_decisions`, L2). It runs no git
command itself and imports nothing from :mod:`athenaeum.librarian`.
"""

from __future__ import annotations

import contextlib
import logging
import random
import re
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from athenaeum import access, storage
from athenaeum.erasure import erasure_commit_line, erasure_marks
from athenaeum.merge_settings import resolve_structured_upsert
from athenaeum.models import StructuredUpsertSpec, generate_uid, parse_frontmatter
from athenaeum.note_progress import NOTE_PROGRESS_NAME, merge_progress
from athenaeum.page_merge import merge_page
from athenaeum.record_merge import KIND_PENDING_MERGES, merge_derived, merge_records
from athenaeum.run_settings import resolve_push_branch, resolve_push_remote
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    LEASE_HELD,
    LEASE_TAKEN,
    AccessDenied,
    BackendKeyError,
    ConflictError,
    DirView,
    HeldPublicWrite,
    HistoryError,
    PushFailureReason,
    PushResult,
    Repository,
    WorkingTreeNotCleanError,
    available_adapters,
    open_history_store,
    repository,
    surface_visibility,
)
from athenaeum.storage import local as storage_local
from athenaeum.store_access import (
    StoreDeclaration,
    StoreDeclarationInvalid,
    load_store_declaration,
)
from athenaeum.store_access_evidence import record_fetch, record_push
from athenaeum.store_boundary import link_forbidden
from athenaeum.store_decisions import (
    PageQuote,
    StoreDecisionRefused,
    _rights,
    file_decision,
    load_queue,
    open_store_scope,
    resolve_decision,
)
from athenaeum.store_links import extract_link_refs
from athenaeum.sync_machine_local import check_repo as _check_machine_local

log = logging.getLogger(__name__)

__all__ = [
    "DECISION_KIND_HELD_PAGE",
    "MAX_PUSH_ATTEMPTS",
    "HeldDecisionRefused",
    "HeldItem",
    "IntegrateResult",
    "PageRoot",
    "RepoSyncPlan",
    "PushOutcome",
    "SyncModeDecision",
    "SyncSettings",
    "SyncStep",
    "SyncReport",
    "answer_held_decision",
    "integrate_remote",
    "make_held_filer",
    "declaration_pull_guard",
    "note_pulled_declarations",
    "plan_repo_syncs",
    "push_after_compile",
    "resolve_sync_mode",
    "sync_before_compile",
    "validate_page_text",
]

MODE_FAST_FORWARD = "fast_forward"
MODE_INTEGRATE = "integrate"

#: Pushes tried in one run before the commits stay local (design note §4.2).
MAX_PUSH_ATTEMPTS = 3
#: The short random wait, in seconds, between two push attempts.
RETRY_WAIT_RANGE = (0.2, 1.5)

REASON_CONTENDED = "contended"
REASON_INTEGRATE_BLOCKED = "integrate-blocked"
REASON_LEASE_HELD = "lease-held"

# Why an integrate was held or blocked.
HELD_STORE_FILE = "store-file"
HELD_UNREGISTERED = "unregistered-path"
HELD_CONTESTED = "contested"
HELD_RECORD = "record"
HELD_ARRIVAL = "arrival"
BLOCK_UNRELATED = "unrelated-histories"
BLOCK_UID_COLLISION = "uid-collision"
BLOCK_FETCH = "fetch-failed"
BLOCK_DIRTY = "uncommitted-changes"
BLOCK_ARRIVAL = "arrival-unrecorded"

_NONE_BLOB = "none"

#: ``kind`` of the decision a held page opens in the store's decision queue.
DECISION_KIND_HELD_PAGE = "held-page"
#: A held page with this reason is not filed: the next run tries it again (§6.4).
REASON_DEFERRED = "deferred"

#: The answers a held-page decision takes, in the order they are offered.
ANSWER_KEEP_REMOTE = "keep-remote"
ANSWER_TAKE_LOCAL = "take-local"
ANSWER_MERGED = "merged"
HELD_ANSWERS = (ANSWER_KEEP_REMOTE, ANSWER_TAKE_LOCAL, ANSWER_MERGED)


# ---------------------------------------------------------------------------
# Section 3.3: which mode applies
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SyncModeDecision:
    """The mode one install acts on for one store, and why.

    ``local_ignored`` is true when the local setting asked for more than the
    store declares (a local ``integrate`` on a store that does not declare it);
    the caller reports that. A local setting may only narrow.
    """

    mode: str
    declared: str  # what the store declares; fast_forward when it declares nothing
    local: str | None
    local_ignored: bool = False
    reason: str = ""

    @property
    def integrate(self) -> bool:
        return self.mode == MODE_INTEGRATE


def resolve_sync_mode(
    declaration: StoreDeclaration | StoreDeclarationInvalid | None,
    local_mode: str | None = None,
) -> SyncModeDecision:
    """Apply design note §3.3: the store's declaration, narrowed locally.

    No declaration, or one that does not parse, is ``fast_forward`` (a declaration
    that cannot be read never widens anything). A local ``fast_forward`` narrows a
    declared ``integrate``. A local ``integrate`` never widens: on a store that does
    not declare it, it is ignored and ``local_ignored`` is set. A local value that is
    neither mode is ignored the same way.
    """
    if declaration is None:
        declared, why = MODE_FAST_FORWARD, "no-declaration"
    elif isinstance(declaration, StoreDeclarationInvalid):
        declared, why = MODE_FAST_FORWARD, "declaration-invalid"
    else:
        declared = declaration.sync.mode
        why = "declared"
    if local_mode is None:
        return SyncModeDecision(declared, declared, None, False, why)
    if local_mode not in (MODE_FAST_FORWARD, MODE_INTEGRATE):
        return SyncModeDecision(declared, declared, local_mode, True, why)
    if local_mode == MODE_INTEGRATE and declared != MODE_INTEGRATE:
        return SyncModeDecision(MODE_FAST_FORWARD, declared, local_mode, True, why)
    if local_mode == MODE_FAST_FORWARD and declared == MODE_INTEGRATE:
        return SyncModeDecision(MODE_FAST_FORWARD, declared, local_mode, False, "narrowed-locally")
    return SyncModeDecision(declared, declared, local_mode, False, why)


# ---------------------------------------------------------------------------
# Settings and result types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PageRoot:
    """A directory of the repository that holds one surface's pages."""

    rel: str  # path from the repository root; "" for the root itself
    surface: str = "wiki"


#: ``(held page, its title, its gist) -> decision id``; see :func:`make_held_filer`.
HeldFiler = Callable[["HeldItem", str, str], str | None]


@dataclass(frozen=True)
class SyncSettings:
    """What the sync needs to know about one repository; every field has a default."""

    page_roots: tuple[PageRoot, ...] = (PageRoot("wiki"),)
    config: Mapping[str, Any] | None = None
    remote: str = "origin"
    max_attempts: int = MAX_PUSH_ATTEMPTS
    wait_range: tuple[float, float] = RETRY_WAIT_RANGE
    sleep: Callable[[float], None] = time.sleep
    rng: random.Random = field(default_factory=random.Random)
    #: Files one held page as a decision and returns its id (``None`` when it could
    #: not be). ``None`` here means no decision is filed (athenaeum#2995).
    file_held: HeldFiler | None = None
    #: Checks one remote-changed raw item of a separately held store:
    #: ``(repo-relative path, remote bytes, blob id) -> (verdict, reason)`` for an item
    #: that is not accepted, ``None`` otherwise. ``None`` here is today's behaviour: no
    #: arrival check (athenaeum#3300, :func:`athenaeum.access.arrival.arrival_checker`).
    arrival: access.arrival.ArrivalCheck | None = None


@dataclass(frozen=True)
class HeldItem:
    """One file, page or page unit that waits for a person; the remote version stays.

    ``uid`` is empty for a file that is not a page. Blob ids only, never text.
    ``path`` and ``units`` (the contested or held unit names) are set for a page;
    ``decision`` is the id of the decision filed for it (athenaeum#2995), empty
    when none was.
    """

    kind: str
    reasons: tuple[str, ...]
    uid: str = ""
    base: str = _NONE_BLOB
    local: str = _NONE_BLOB
    remote: str = _NONE_BLOB
    path: str = ""
    units: tuple[str, ...] = ()
    decision: str = ""


@dataclass(frozen=True)
class IntegrateResult:
    """What :func:`integrate_remote` did.

    ``status`` is ``up-to-date``, ``fast-forward``, ``merged``, ``blocked`` or
    ``failed``. ``pages_changed_both`` is the uid of each page changed on both sides.
    """

    status: str
    commit: str | None = None
    held: tuple[HeldItem, ...] = ()
    pages_changed_both: tuple[str, ...] = ()
    reason: str = ""
    #: The remote tip this integrate fetched (``None`` when the fetch failed): the
    #: remote's value before a push that follows (athenaeum#2928).
    remote_tip: str | None = None
    #: ``(old uid, new uid)`` of each local page re-minted by this integrate (§7.4).
    reminted: tuple[tuple[str, str], ...] = ()
    #: The uid of each page deleted in this integrate because a side's deletion
    #: commit carried the erasure mark (§5.1). Uids only.
    erased: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status in ("up-to-date", "fast-forward", "merged")


@dataclass(frozen=True)
class PushOutcome:
    """Outcome of :func:`push_after_compile`: ``reason`` is set exactly when not ``ok``."""

    ok: bool
    attempts: int
    reason: str | None = None
    detail: str = ""
    #: The remote tip as it stood just before the push that succeeded, and the commit
    #: that push published. Both ``None`` unless the push succeeded and the tip was
    #: known; the filing checks after a push read them (athenaeum#2928).
    remote_before: str | None = None
    pushed: str | None = None
    #: Local pages re-minted by the integrates this push needed (athenaeum#2996).
    reminted: int = 0


@dataclass(frozen=True)
class SyncStep:
    """One row of the run summary: a step, how it went, and why when it did not."""

    step: str  # snapshot | fetch | integrate | push
    outcome: str  # ok | failed | skipped
    reason: str = ""


@dataclass
class SyncReport:
    """Everything one repository's sync did, one :class:`SyncStep` per step."""

    mode: str = MODE_INTEGRATE
    steps: list[SyncStep] = field(default_factory=list)
    integrate: IntegrateResult | None = None
    push: PushOutcome | None = None

    def add(self, step: str, outcome: str, reason: str = "") -> None:
        self.steps.append(SyncStep(step, outcome, reason))


# ---------------------------------------------------------------------------
# The repository handle every git call goes through
# ---------------------------------------------------------------------------


def _handle(
    repo: Path | Repository, branch: str | None, remote: str = "origin"
) -> Repository | None:
    """The :class:`~athenaeum.storage.Repository` of *repo* for *branch* and *remote*.

    ``None`` when *repo* is in no git repository, which every caller reports as the
    failed step the same condition always was.
    """
    if isinstance(repo, Repository):
        return repo
    return repository(repo, remote=remote, branch=branch)


def _require(
    repo: Path | Repository, branch: str | None = None, remote: str = "origin"
) -> Repository:
    handle = _handle(repo, branch, remote)
    if handle is None:
        raise HistoryError(f"{repo} is not a git repository")
    return handle


def _read_at(repo: Repository, rev: str, path: str) -> bytes | None:
    """*path* at *rev* (what a checkout writes), ``None`` when absent; an unknown *rev* raises."""
    return repo.read_path_at(path, rev, missing_ok=False)


def _blob_at(repo: Repository, rev: str, path: str) -> str | None:
    """The blob id of *path* at *rev*, ``None`` when absent there."""
    return repo.content_id_at(path, rev)


# ---------------------------------------------------------------------------
# Section 4: the sequence
# ---------------------------------------------------------------------------


def sync_before_compile(
    repo: Path, branch: str, settings: SyncSettings | None = None
) -> SyncReport:
    """Steps 2 to 4: snapshot, fetch, integrate. The caller holds the run lock (step 1).

    Never raises for a git or network failure; each is reported as a failed step and
    the run proceeds against the local tree, as it does today.
    """
    report = SyncReport()
    cfg = settings or SyncSettings()
    handle = _handle(repo, branch, cfg.remote)
    if handle is None:
        return _sync_outside_a_repository(repo, cfg, report)
    if not _take_lease(handle, report):
        return report
    try:
        return _sync_before_compile(handle, branch, cfg, report)
    except BaseException:
        # An exception here would otherwise leave the lease held until the process
        # ends; a normal return keeps it, because the compile and push follow.
        handle.release_lease()
        raise


def _sync_outside_a_repository(repo: Path, cfg: SyncSettings, report: SyncReport) -> SyncReport:
    """The rows for a directory in no git repository: no lease, nothing to commit or fetch."""
    report.add("lease", "skipped", "no-git-dir")
    _report_machine_local(repo, report)
    report.add("snapshot", "skipped", "nothing-to-commit")
    record_fetch(repo, cfg.remote, False)
    report.integrate = IntegrateResult("failed", reason=BLOCK_FETCH)
    report.add("fetch", "failed", BLOCK_FETCH)
    report.add("integrate", "skipped", BLOCK_FETCH)
    return report


def _sync_before_compile(
    repo: Repository, branch: str, cfg: SyncSettings, report: SyncReport
) -> SyncReport:
    _report_machine_local(repo, report)
    try:
        sha = repo.snapshot("athenaeum sync: snapshot before integrate")
    except HistoryError as exc:
        report.add("snapshot", "failed", "commit-failed")
        log.warning("athenaeum sync: snapshot failed in %s: %s", repo.root, exc)
        report.add("integrate", "skipped", BLOCK_DIRTY)
        return report
    report.add("snapshot", "ok" if sha else "skipped", "" if sha else "nothing-to-commit")
    result = integrate_remote(repo.root, branch, cfg)
    fetched = not (result.status == "failed" and result.reason == BLOCK_FETCH)
    record_fetch(repo.root, cfg.remote, fetched)
    report.integrate = result
    if result.status == "failed" and result.reason == BLOCK_FETCH:
        report.add("fetch", "failed", result.reason)
        report.add("integrate", "skipped", result.reason)
        return report
    report.add("fetch", "ok")
    report.add(
        "integrate", "ok" if result.ok else "failed", result.status if result.ok else result.reason
    )
    return report


def _take_lease(repo: Repository, report: SyncReport) -> bool:
    """Section 9: the repository lease inside the git directory; ``False`` to skip.

    Another process holds it: the repository is skipped and reported, never
    integrated concurrently. Where no lease can be taken (no ``flock``) the sync goes
    on unguarded, as the run lock does.
    """
    status, reason = repo.lease()
    if status == LEASE_HELD:
        report.add("lease", "skipped", reason)
        report.add("integrate", "skipped", reason)
        return False
    report.add("lease", "ok" if status == LEASE_TAKEN else "skipped", reason)
    return True


def _report_machine_local(repo: Repository | Path, report: SyncReport) -> None:
    """Section 5, S6b: a tracked machine-local file is a ``machine-local-files`` row.

    Read-only and run before the snapshot, so a file the snapshot is about to add
    is not counted. It only reports; the sync goes on. Paths go to the log, the
    summary row carries the count.
    """
    where = repo.root if isinstance(repo, Repository) else repo
    paths, error = _check_machine_local(where)
    if error:
        report.add("machine-local-files", "skipped", error)
    elif paths:
        log.warning(
            "athenaeum sync: machine-local file(s) tracked in %s: %s", where, ", ".join(paths)
        )
        report.add("machine-local-files", "failed", f"tracked={len(paths)}")
    else:
        report.add("machine-local-files", "ok")


def push_after_compile(
    repo: Path,
    branch: str,
    settings: SyncSettings | None = None,
    report: SyncReport | None = None,
) -> PushOutcome:
    """Steps 6 and 7 under the repository lease (section 9); see :func:`_push_after_compile`.

    The lease is taken here when the run did not already hold it, and dropped on the
    way out: the push ends the sequence. A lease held by another process means no
    push: ``reason=lease-held``.
    """
    cfg = settings or SyncSettings()
    handle = _handle(repo, branch, cfg.remote)
    if handle is None:
        # In no repository: nothing is committed, no tip is fetched and the push fails.
        detail = "not a git repository"
        outcome = PushOutcome(False, 1, "other", detail)
        record_push(repo, cfg.remote, False, detail)
        if report is not None:
            report.push = outcome
            report.add("push", "failed", "other")
        return outcome
    status, reason = handle.lease()
    if status == LEASE_HELD:
        outcome = PushOutcome(False, 0, REASON_LEASE_HELD, reason)
        if report is not None:
            report.push = outcome
            report.add("push", "failed", REASON_LEASE_HELD)
        return outcome
    try:
        return _push_after_compile(handle, branch, cfg, report)
    finally:
        handle.release_lease()


def _push_after_compile(
    repo: Repository,
    branch: str,
    cfg: SyncSettings,
    report: SyncReport | None = None,
) -> PushOutcome:
    """Steps 6 and 7: push without force; on a rejection integrate and push again.

    Up to ``settings.max_attempts`` pushes, with a short random wait between them. A
    rejection is the only thing retried: any other failure (no network, no permission)
    is reported at once. After the last rejection the commits stay local and the outcome
    is ``reason=contended``. Records one ``push`` step on *report* when given.
    """
    try:
        repo.snapshot("athenaeum sync: snapshot before push")
    except HistoryError:
        outcome = PushOutcome(False, 0, "other", "snapshot-failed")
    else:
        outcome = _push_loop(repo, branch, cfg, _remote_tip_or_none(repo))
        record_push(repo.root, cfg.remote, outcome.ok, outcome.detail or outcome.reason or "")
    if report is not None:
        report.push = outcome
        report.add("push", "ok" if outcome.ok else "failed", outcome.reason or "")
    return outcome


def _remote_tip_or_none(repo: Repository) -> str | None:
    """The remote tip right now, for the filing checks; ``None`` on any failure.

    The fetch adds objects only. A failure here never stops the push: without the
    tip the checks after it simply do not run.
    """
    try:
        return repo.fetch()
    except HistoryError:
        return None


def _push_loop(
    repo: Repository, branch: str, cfg: SyncSettings, remote_before: str | None = None
) -> PushOutcome:
    attempts = 0
    detail = ""
    reminted = 0
    while attempts < max(1, cfg.max_attempts):
        attempts += 1
        result: PushResult = repo.push()
        if result.ok:
            return PushOutcome(
                True,
                attempts,
                remote_before=remote_before,
                pushed=repo.head(),
                reminted=reminted,
            )
        detail = result.detail
        if result.reason is not PushFailureReason.REJECTED_REMOTE_MOVED:
            return PushOutcome(False, attempts, "other", detail, reminted=reminted)
        if attempts >= max(1, cfg.max_attempts):
            break
        cfg.sleep(cfg.rng.uniform(*cfg.wait_range))
        try:
            repo.snapshot("athenaeum sync: snapshot before integrate")
        except HistoryError:
            return PushOutcome(
                False, attempts, REASON_INTEGRATE_BLOCKED, BLOCK_DIRTY, reminted=reminted
            )
        merged = integrate_remote(repo.root, branch, cfg)
        if not merged.ok:
            return PushOutcome(
                False, attempts, REASON_INTEGRATE_BLOCKED, merged.reason, reminted=reminted
            )
        remote_before = merged.remote_tip
        reminted += len(merged.reminted)
    return PushOutcome(False, attempts, REASON_CONTENDED, detail, reminted=reminted)


# ---------------------------------------------------------------------------
# Section 4.1: integrate
# ---------------------------------------------------------------------------


def integrate_remote(
    repo: Path, branch: str, settings: SyncSettings | None = None
) -> IntegrateResult:
    """Fetch the remote branch and bring it into local *branch* (design note §4.1)."""
    cfg = settings or SyncSettings()
    handle = _handle(repo, branch, cfg.remote)
    if handle is None:
        log.warning("athenaeum sync: fetch failed in %s: not a git repository", repo)
        return IntegrateResult("failed", reason=BLOCK_FETCH)
    try:
        tip = handle.fetch()
    except HistoryError as exc:
        log.warning("athenaeum sync: fetch failed in %s: %s", handle.root, exc)
        return IntegrateResult("failed", reason=BLOCK_FETCH)
    return replace(_integrate_at(handle, tip, cfg), remote_tip=tip)


def _integrate_at(repo: Repository, tip: str, cfg: SyncSettings) -> IntegrateResult:
    local_rev = repo.head()
    if local_rev is None:
        return IntegrateResult("failed", reason="no-local-commit")
    if repo.is_ancestor(tip, local_rev):
        return IntegrateResult("up-to-date")
    if repo.is_ancestor(local_rev, tip):
        arrived = set(repo.changed_paths(local_rev, tip))
        if not _note_declaration_arrivals(repo, local_rev, tip):
            return IntegrateResult("blocked", reason=BLOCK_ARRIVAL)
        try:
            repo.fast_forward(tip)
        except HistoryError:
            return IntegrateResult("blocked", reason=BLOCK_DIRTY)
        held = _arrival_held(repo, tip, arrived, cfg)
        return IntegrateResult("fast-forward", commit=tip, held=tuple(held))
    ancestor = repo.merge_base(local_rev, tip)
    if ancestor is None:
        return IntegrateResult("blocked", reason=BLOCK_UNRELATED)
    return _merge(repo, ancestor, local_rev, tip, cfg)


def _classify(path: str, roots: tuple[PageRoot, ...]) -> tuple[str, PageRoot | None]:
    """The kind of file *path* is (design note §5): page, record, derived, store or unregistered."""
    pure = PurePosixPath(path)
    if f"/{path}".endswith("/_store/settings-seen"):  # wiki/ or a page root at the top
        return "settings-record", None
    if "_store" in pure.parts[:-1]:
        return "store", None
    parent = "" if str(pure.parent) == "." else str(pure.parent)
    root = next((r for r in roots if r.rel.strip("/") == parent), None)
    if root is None:
        return "unregistered", None
    if pure.name == "_pending_merges.md":
        return "record", root
    if pure.name == NOTE_PROGRESS_NAME:
        return "note-progress", root
    if pure.name == "_index.md":
        return "derived", root
    if pure.suffix == ".md" and not pure.name.startswith("_"):
        return "page", root
    return "unregistered", root


def _text(data: bytes | None) -> tuple[str | None, bool]:
    """``(text, readable)``: ``None`` data is an absent file and readable."""
    if data is None:
        return None, True
    try:
        return data.decode("utf-8"), True
    except UnicodeDecodeError:
        return None, False


def _uid_of(*texts: str | None) -> str:
    for text in texts:
        if not text:
            continue
        meta, _ = parse_frontmatter(text)
        if isinstance(meta, dict) and meta.get("uid"):
            return str(meta["uid"])
    return ""


def _merge(
    repo: Repository, ancestor: str, local: str, tip: str, cfg: SyncSettings
) -> IntegrateResult:
    local_changed = set(repo.changed_paths(ancestor, local))
    remote_changed = set(repo.changed_paths(ancestor, tip))
    if not _note_declaration_arrivals(repo, ancestor, tip):
        return IntegrateResult("blocked", reason=BLOCK_ARRIVAL)
    specs = resolve_structured_upsert(dict(cfg.config) if cfg.config is not None else None)

    final: dict[str, bytes | None] = {}  # merged content of every path either side changed
    held: list[HeldItem] = []
    page_lines: list[tuple[str, str]] = []  # (uid, rest) of a Page line, in path order
    erased: list[str] = []  # uids of pages deleted as an erasure (§5.1)
    both_pages: dict[str, tuple[str, bytes | None, str | None, str | None]] = {}
    roots = cfg.page_roots

    for path in sorted(local_changed | remote_changed):
        mine = _read_at(repo, local, path)
        theirs = _read_at(repo, tip, path)
        if path not in remote_changed:
            final[path] = mine
            continue
        if path not in local_changed:
            final[path] = theirs
            continue
        base_bytes = _read_at(repo, ancestor, path)
        kind, root = _classify(path, roots)
        blobs = {
            "base": _blob_at(repo, ancestor, path) or _NONE_BLOB,
            "local": _blob_at(repo, local, path) or _NONE_BLOB,
            "remote": _blob_at(repo, tip, path) or _NONE_BLOB,
        }
        if mine == theirs:
            final[path] = theirs
            if kind == "page":
                uid = _uid_of(_text(theirs)[0])
                both_pages[path] = (uid, theirs, None, None)
                line = (
                    f"resolver=rule base={blobs['base']} local={blobs['local']} "
                    f"remote={blobs['remote']} result={blobs['remote']}"
                )
                page_lines.append((uid, line))
            continue
        base_t, base_ok = _text(base_bytes)
        mine_t, mine_ok = _text(mine)
        theirs_t, theirs_ok = _text(theirs)
        readable = base_ok and mine_ok and theirs_ok
        if kind == "settings-record":
            final[path] = storage_local.merge_settings_records(mine, theirs)
        elif kind == "note-progress":
            final[path] = merge_progress(mine, theirs)
        elif kind == "store":
            final[path] = theirs
            held.append(_held_item(HELD_STORE_FILE, ("config-never-merged",), blobs))
        elif kind == "page" and root is not None and _erased_uid(
            repo, (ancestor, local, tip), path, (base_t, mine_t, theirs_t)
        ):
            erased.append(_uid_of(base_t, mine_t, theirs_t))
            final[path] = None
        elif kind == "page" and root is not None:
            _merge_one_page(
                path,
                base_t,
                mine_t,
                theirs_t,
                readable,
                theirs,
                specs,
                blobs,
                repo,
                final,
                held,
                page_lines,
                both_pages,
            )
        elif kind == "record" and readable and mine_t is not None and theirs_t is not None:
            rec = merge_records(KIND_PENDING_MERGES, mine_t, theirs_t)
            final[path] = rec.text.encode("utf-8")
            if rec.held:
                reasons = tuple(sorted({h.reason for h in rec.held}))
                held.append(_held_item(HELD_RECORD, reasons, blobs))
        elif kind == "derived" and readable:
            der = merge_derived(mine_t, theirs_t, take="remote")
            final[path] = der.text.encode("utf-8") if der.text is not None else None
        else:
            # A record or regenerated file missing on one side, or any path no rule names.
            final[path] = theirs
            held.append(_held_item(HELD_UNREGISTERED, ("no-rule-for-path",), blobs))

    reminted = _resolve_uid_collisions(
        repo,
        (ancestor, local, tip),
        (local_changed, remote_changed),
        specs,
        roots,
        final,
        held,
        page_lines,
        both_pages,
    )

    held.extend(_arrival_held(repo, tip, remote_changed, cfg))

    _validate(repo, local, tip, final, both_pages, held, page_lines, roots, cfg.config)

    # One uid still on two pages either side changed (§7.4 could not settle it: the uid
    # is in the common ancestor, or more than two pages carry it) blocks the integrate.
    seen: dict[str, str] = {}
    for path in sorted(final):
        kind, _ = _classify(path, roots)
        text, _ok = _text(final[path])
        if kind != "page" or text is None:
            continue
        uid = _uid_of(text)
        if uid and seen.setdefault(uid, path) != path:
            return IntegrateResult("blocked", reason=BLOCK_UID_COLLISION)

    held = _file_held_pages(repo, tip, held, page_lines, cfg.file_held)

    changes = {
        p: data for p, data in final.items() if data != _read_at(repo, local, p)
    }
    message = _message(tip, page_lines, held, reminted, erased)
    try:
        commit = repo.integrate(ancestor, local, tip, changes, message=message)
    except WorkingTreeNotCleanError:
        return IntegrateResult("blocked", reason=BLOCK_DIRTY)
    except (HistoryError, ConflictError) as exc:
        log.warning("athenaeum sync: merge commit failed in %s: %s", repo.root, exc)
        return IntegrateResult("failed", reason="merge-commit-failed")
    uids = tuple(uid for uid, _ in page_lines)
    return IntegrateResult(
        "merged",
        commit=commit,
        held=tuple(held),
        pages_changed_both=uids,
        reminted=tuple(reminted),
        erased=tuple(erased),
    )


# ---------------------------------------------------------------------------
# Arrival checks and the store declaration (athenaeum#3300)
# ---------------------------------------------------------------------------


_DECLARATION_GLOB = "**/_store/access.yaml"


def _is_declaration(path: str) -> bool:
    """Whether *path* is a store declaration, whatever its case: on a case-insensitive
    filesystem ``_store/Access.yaml`` is read as the declaration."""
    return tuple(part.casefold() for part in PurePosixPath(path).parts[-2:]) == (
        "_store",
        "access.yaml",
    )


def _scope_of(surface: Path) -> str:
    """The key a surface's declaration pin and arrivals live under.

    Folded for case and Unicode normalisation, so the spelling history gives the
    directory (``Wiki/``) and the one the install configures (``wiki/``) are one key on a
    volume that reads them as one directory.
    """
    resolved = str(storage_local.probe(surface).resolved)
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", resolved).casefold())


def _declaration_scope(repo_root: Path, declaration_path: str) -> str:
    """The key the pin of the declaration at *declaration_path* (in the repository) lives under."""
    return _scope_of(repo_root / PurePosixPath(declaration_path).parent.parent)


def _declaration_versions(
    repo: Repository, base: str | None, tip: str
) -> list[tuple[str, bytes | None]]:
    """Every ``_store/access.yaml`` version in ``base..tip`` as ``(path, bytes)``.

    ``None`` bytes is a deletion. Each commit of the range that touches a declaration
    is read, side branches included, so a version the range later changed again or
    reverted is listed too (a path compared only at *tip* would miss it). A *base* of
    ``None`` is a repository with no commit yet: the whole history of *tip*.
    """
    out: list[tuple[str, bytes | None]] = []
    for rev, path in repo.commits_touching(base, tip, _DECLARATION_GLOB):
        if _is_declaration(path):
            out.append((path, _read_at(repo, rev, path)))
    return out


def _note_declaration_arrivals(repo: Repository, base: str | None, tip: str) -> bool:
    """Record each ``_store/access.yaml`` version in ``base..tip``, before it can reach the tree.

    A deletion is recorded as an arrival too, so the absence is never read as a local
    edit. The receiver's own pin decides which declaration is authority
    (:func:`athenaeum.access.arrival.trusted_declaration`); a version recorded here as
    arrived is never taken as one. ``False`` when a record could not be made: the
    integrate must then not touch the tree.

    What is recorded is the blob's bytes, so first pin the checkout to write them: an
    in-tree ``.gitattributes`` must not make the file on disk differ from the recording.
    """
    try:
        repo.pin_checkout_bytes(_DECLARATION_GLOB)
    except Exception as exc:  # noqa: BLE001 - fail closed: an unpinned checkout is not recorded
        log.warning("athenaeum sync: checkout of %s not pinned: %s", repo.root, exc)
        return False
    try:
        versions = _declaration_versions(repo, base, tip)
    except HistoryError as exc:
        log.warning("athenaeum sync: store declarations in %s not read: %s", repo.root, exc)
        return False
    for path, data in versions:
        try:
            access.arrival.record_declaration_arrival(_declaration_scope(repo.root, path), data)
        except access.arrival.ArrivalError as exc:
            log.warning("athenaeum sync: %s in %s not applied: %s", path, repo.root, exc)
            return False
    return True


def declaration_pull_guard(repo: Repository, tip: str) -> str | None:
    """Why a plain ``git pull --ff-only`` of the fetched *tip* must not run, or ``None``.

    Call it after the fetch and before the pull (athenaeum#3300). It refuses when an
    incoming ``_store/access.yaml`` has uncommitted local changes (the pull's autostash
    would merge the two into bytes that match no recorded version), and otherwise records
    every ``_store/access.yaml`` version in the incoming range (``HEAD..tip``) as arrived,
    refusing when a record cannot be made. The answer is a reason to log; ``None`` means
    go ahead.
    """
    try:  # before anything can be checked out under pushed attributes
        repo.pin_checkout_bytes(_DECLARATION_GLOB)
    except Exception as exc:  # noqa: BLE001 - fail closed
        log.warning("athenaeum sync: checkout of %s not pinned: %s", repo.root, exc)
        return "the checkout of store declarations could not be pinned"
    head = repo.head()  # ``None`` for a repository with no commit: everything is incoming
    if head is not None and repo.is_ancestor(tip, head):
        return None
    try:
        incoming = sorted({p for p, _ in _declaration_versions(repo, head, tip)})
    except HistoryError:
        return "the incoming store declarations could not be read"
    dirty = repo.uncommitted(incoming) if incoming else []
    if dirty:
        return (
            f"{', '.join(dirty)} has uncommitted local changes and the incoming range "
            "changes it; commit or discard them first"
        )
    if not _note_declaration_arrivals(repo, head, tip):
        return "an incoming store declaration was not recorded"
    return None


def note_pulled_declarations(repo: Repository, old_head: str | None) -> bool:
    """Record every ``_store/access.yaml`` version between *old_head* and the new ``HEAD``.

    For after a pull has landed, as a check. The pull merges the tip that
    :func:`declaration_pull_guard` fetched and recorded, so this finds nothing new unless the
    pull brought more than that tip (a hook, a rewritten ref). ``False`` when a record could not
    be made; the file is then already in the tree and unrecorded.
    """
    new_head = repo.head()
    if new_head is None or new_head == old_head:
        return True
    return _note_declaration_arrivals(repo, old_head, new_head)


def _is_raw_item(path: str, roots: tuple[PageRoot, ...]) -> bool:
    """A ``.md`` / ``.jsonl`` file that is neither a page, a record, derived, nor engine state."""
    pure = PurePosixPath(path)
    return (
        pure.suffix in (".md", ".jsonl")
        and not pure.name.startswith("_")
        and _classify(path, roots)[0] == "unregistered"
    )


def _arrival_held(
    repo: Repository, tip: str, changed: set[str], cfg: SyncSettings
) -> list[HeldItem]:
    """One ``arrival`` :class:`HeldItem` for each remote-changed raw item that is not accepted.

    Reads each item at the remote tip. The bytes land in the tree as usual: nothing is
    rewritten or removed. Reasons are ``(verdict, reason)``; blob ids only.
    """
    check = cfg.arrival
    if check is None:
        return []
    out: list[HeldItem] = []
    for path in sorted(changed):
        if not _is_raw_item(path, cfg.page_roots):
            continue
        data = _read_at(repo, tip, path)
        if data is None:
            continue
        blob = _blob_at(repo, tip, path)
        try:
            judged = check(path, data, blob)
        except Exception:  # noqa: BLE001 - a failing check holds the item; it never ends the sync
            log.warning("athenaeum sync: arrival check of %s failed", path)
            judged = ("quarantined", "check-failed")
        if judged is not None:
            out.append(
                HeldItem(HELD_ARRIVAL, judged, remote=blob or _NONE_BLOB, path=path)
            )
    return out


def _load_trusted_declaration(root: Path) -> StoreDeclaration | StoreDeclarationInvalid | None:
    """The declaration this install trusts at surface *root*: its pin, never an arrived file.

    Applies to every store. A file in the tree that is not a recorded arrival is pinned and
    used; one that is a recorded arrival gives the earlier pin, or no declaration when
    there is none.
    """
    scope = _scope_of(root)
    return load_store_declaration(
        root, trust=lambda raw: access.arrival.trusted_declaration(scope, raw)
    )


def _erased_uid(
    repo: Repository,
    revs: tuple[str, str, str],
    path: str,
    texts: tuple[str | None, str | None, str | None],
) -> bool:
    """Whether *path* was deleted on a side by a commit marked as an erasure (§5.1).

    Reads the history between the common ancestor and the side that deleted the
    page, through the store seam. A deletion without the mark is an ordinary
    retire and is left to the page merge.
    """
    ancestor, local, tip = revs
    base_t, mine_t, theirs_t = texts
    uid = _uid_of(base_t, mine_t, theirs_t)
    if not uid:
        return False
    for side_rev, side_text in ((local, mine_t), (tip, theirs_t)):
        if side_text is not None:
            continue  # this side did not delete the page
        for message in repo.deletion_messages(path, ancestor, side_rev):
            if uid in erasure_marks(message):
                return True
    return False


def _merge_one_page(
    path: str,
    base_t: str | None,
    mine_t: str | None,
    theirs_t: str | None,
    readable: bool,
    theirs: bytes | None,
    specs: Mapping[str, StructuredUpsertSpec],
    blobs: dict[str, str],
    repo: Repository,
    final: dict[str, bytes | None],
    held: list[HeldItem],
    page_lines: list[tuple[str, str]],
    both_pages: dict[str, tuple[str, bytes | None, str | None, str | None]],
) -> None:
    uid = _uid_of(theirs_t, mine_t, base_t)
    if not readable:
        final[path] = theirs
        held.append(_held_page(("unreadable",), uid, blobs, path))
        page_lines.append((uid or "unknown", _held_line(blobs, ("unreadable",), blobs["remote"])))
        return
    ptype = ""
    for text in (theirs_t, mine_t, base_t):
        meta, _ = parse_frontmatter(text) if text else ({}, "")
        if isinstance(meta, dict) and meta.get("type"):
            ptype = str(meta["type"])
            break
    merged = merge_page(base_t, mine_t, theirs_t, specs.get(ptype))
    data = merged.text.encode("utf-8") if merged.text is not None else None
    final[path] = data
    result_blob = repo.content_id_of(data) if data is not None else _NONE_BLOB
    reasons = tuple(
        dict.fromkeys([HELD_CONTESTED] * bool(merged.contested) + [h.reason for h in merged.held])
    )
    both_pages[path] = (uid, data, mine_t, theirs_t)
    if reasons:
        units = tuple(dict.fromkeys([*merged.contested, *(h.unit for h in merged.held)]))
        held.append(_held_page(reasons, uid, blobs, path, units))
        page_lines.append((uid or "unknown", _held_line(blobs, reasons, result_blob)))
    else:
        page_lines.append(
            (
                uid or "unknown",
                f"resolver=rule base={blobs['base']} local={blobs['local']} "
                f"remote={blobs['remote']} result={result_blob}",
            )
        )


def _held_item(
    kind: str,
    reasons: tuple[str, ...],
    blobs: Mapping[str, str],
    uid: str = "",
    path: str = "",
    units: tuple[str, ...] = (),
) -> HeldItem:
    return HeldItem(kind, reasons, uid, blobs["base"], blobs["local"], blobs["remote"], path, units)


def _held_page(
    reasons: tuple[str, ...],
    uid: str,
    blobs: Mapping[str, str],
    path: str,
    units: tuple[str, ...] = (),
) -> HeldItem:
    return _held_item("page", reasons, blobs, uid, path, units)


def _held_line(blobs: Mapping[str, str], reasons: tuple[str, ...], result: str) -> str:
    return (
        f"resolver=held reason={','.join(reasons)} base={blobs['base']} "
        f"local={blobs['local']} remote={blobs['remote']} result={result}"
    )


def _file_held_pages(
    repo: Path | Repository,
    tip: str,
    held: list[HeldItem],
    page_lines: list[tuple[str, str]],
    file_held: HeldFiler | None,
) -> list[HeldItem]:
    """File one decision per held page and put its id on the page's line (§6.3, §6.4).

    One decision per page: a page held for two reasons (a contested unit and a failed
    check) is one item. A page with no uid cannot be named in a decision, and a
    ``deferred`` page is tried again on the next run; neither is filed. A filer that
    cannot file (returns ``None``) leaves the line as it was: the page is still held
    and the push still goes ahead. Returns *held* with ``decision`` set where filed.
    """
    if file_held is None:
        return held
    handle = _require(repo)
    by_path: dict[str, HeldItem] = {}
    for item in held:
        if item.kind != "page" or not item.path or not item.uid:
            continue
        prior = by_path.get(item.path)
        if prior is None:
            by_path[item.path] = item
        else:
            by_path[item.path] = replace(
                prior,
                reasons=tuple(dict.fromkeys([*prior.reasons, *item.reasons])),
                units=tuple(dict.fromkeys([*prior.units, *item.units])),
            )
    ids: dict[str, str] = {}
    for path, item in by_path.items():
        if REASON_DEFERRED in item.reasons:
            continue
        text, _ok = _text(_read_at(handle, tip, path))
        meta, body = parse_frontmatter(text) if text else ({}, "")
        meta = meta if isinstance(meta, dict) else {}
        title = str(meta.get("name") or "")
        gist = str(meta.get("description") or "") or next(
            (ln.strip() for ln in body.splitlines() if ln.strip() and not ln.startswith("#")), ""
        )
        decision = file_held(item, title, gist)
        if decision:
            ids[path] = decision
    if not ids:
        return held
    by_uid = {by_path[p].uid: d for p, d in ids.items()}
    for i, (uid, rest) in enumerate(page_lines):
        if uid in by_uid and rest.startswith("resolver=held"):
            page_lines[i] = (uid, f"{rest} decision={by_uid[uid]}")
    return [
        replace(h, decision=ids[h.path]) if h.kind == "page" and h.path in ids else h for h in held
    ]


def _message(
    tip: str,
    page_lines: list[tuple[str, str]],
    held: list[HeldItem],
    reminted: list[tuple[str, str]] | None = None,
    erased: list[str] | None = None,
) -> str:
    lines = [f"athenaeum sync: integrate {tip[:12]}", "", "Athenaeum-Sync: 1"]
    lines += [f"Athenaeum-Page: {uid} {rest}" for uid, rest in page_lines]
    lines += [
        f"Athenaeum-Held: kind={h.kind} reason={','.join(h.reasons)} "
        f"base={h.base} local={h.local} remote={h.remote}"
        for h in held
        if not h.uid
    ]
    lines += [f"Athenaeum-Uid-Reminted: {old} {new}" for old, new in reminted or ()]
    lines += [erasure_commit_line(uid) for uid in erased or ()]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Section 7.4: when two installs minted the same uid (athenaeum#2996)
# ---------------------------------------------------------------------------


def _normalised_name(meta: Mapping[str, Any]) -> str:
    return " ".join(str(meta.get("name") or "").casefold().split())


def _identity(text: str | None) -> tuple[str, str]:
    """``(type, normalised name)`` of a page text: what §7.4 compares."""
    meta, _ = parse_frontmatter(text) if text else ({}, "")
    meta = meta if isinstance(meta, dict) else {}
    return str(meta.get("type") or "").strip(), _normalised_name(meta)


def _uid_in_ancestor(
    repo: Repository, ancestor: str, roots: tuple[PageRoot, ...], uid: str
) -> bool:
    for root in roots:
        for path in repo.list_paths_at(ancestor, root.rel):
            if _classify(path, roots)[0] != "page":
                continue
            if _uid_of(_text(_read_at(repo, ancestor, path))[0]) == uid:
                return True
    return False


def _token(old: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(old)}(?![A-Za-z0-9_-])")


def _rewrite(text: str, pairs: list[tuple[str, str]], keep: set[str]) -> str:
    """Replace each old token with its new one, on every line not in *keep*."""
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        if line.rstrip("\r\n") not in keep:
            for old, new in pairs:
                line = _token(old).sub(new, line)
        out.append(line)
    return "".join(out)


def _remint(
    repo: Repository,
    revs: tuple[str, str, str],
    local_changed: set[str],
    old: str,
    path: str,
    new: str,
    roots: tuple[PageRoot, ...],
    final: dict[str, bytes | None],
    both_pages: dict[str, tuple[str, bytes | None, str | None, str | None]],
) -> None:
    """Give the local page at *path* the uid *new*, rename it, rewrite local references."""
    ancestor, _local, tip = revs
    pure = PurePosixPath(path)
    renamed = path
    pairs = [(old, new)]
    if pure.stem == old or pure.stem.startswith(old + "-"):
        new_stem = new + pure.stem[len(old) :]
        renamed = str(pure.with_name(new_stem + pure.suffix))
        pairs.insert(0, (pure.stem, new_stem))
    data = final[path]
    assert data is not None
    final[path] = None
    final[renamed] = _rewrite(data.decode("utf-8"), pairs, set()).encode("utf-8")
    # References made in the same unpublished local commits: lines of a locally changed
    # page that neither the common ancestor nor the remote has. A line already published
    # (in the ancestor or on the remote) is never rewritten. A pending-merges record can
    # name a page by its ``<uid>-<slug>.md`` file, so records are rewritten like pages.
    for other in sorted(local_changed - {path}):
        current = final.get(other)
        if current is None or _classify(other, roots)[0] not in ("page", "record"):
            continue
        text, ok = _text(current)
        if text is None or not ok:
            continue
        published: set[str] = set()
        for rev in (ancestor, tip):
            theirs, _ok = _text(_read_at(repo, rev, other))
            published.update((theirs or "").splitlines())
        rewritten = _rewrite(text, pairs, published)
        if rewritten != text:
            final[other] = rewritten.encode("utf-8")
            if other in both_pages:
                uid, _data, mine_t, theirs_t = both_pages[other]
                both_pages[other] = (uid, final[other], mine_t, theirs_t)


def _resolve_uid_collisions(
    repo: Repository,
    revs: tuple[str, str, str],
    changed: tuple[set[str], set[str]],
    specs: Mapping[str, StructuredUpsertSpec],
    roots: tuple[PageRoot, ...],
    final: dict[str, bytes | None],
    held: list[HeldItem],
    page_lines: list[tuple[str, str]],
    both_pages: dict[str, tuple[str, bytes | None, str | None, str | None]],
) -> list[tuple[str, str]]:
    """Settle each uid that two pages of the merged tree carry (design note §7.4).

    Reads each page's uid from the merged tree through the seam; no index. A uid added
    on both sides (one new local page, one new remote page, neither in the common
    ancestor) is, with the same ``type`` and normalised ``name``, one page merged
    against an empty ancestor; otherwise the local page is re-minted. Anything else is
    left in place and blocks the integrate. Returns ``(old, new)`` for each re-mint.
    """
    ancestor, local, tip = revs
    local_changed, remote_changed = changed
    by_uid: dict[str, list[str]] = {}
    for path in sorted(final):
        text, _ok = _text(final[path])
        if text is None or _classify(path, roots)[0] != "page":
            continue
        uid = _uid_of(text)
        if uid:
            by_uid.setdefault(uid, []).append(path)
    used = set(by_uid)
    reminted: list[tuple[str, str]] = []
    for uid, paths in by_uid.items():
        if len(paths) != 2:
            continue
        added = [_read_at(repo, ancestor, p) is None for p in paths]
        local_new = [
            p for p, new in zip(paths, added) if new and p in local_changed - remote_changed
        ]
        remote_new = [
            p for p, new in zip(paths, added) if new and p in remote_changed - local_changed
        ]
        if len(local_new) != 1 or len(remote_new) != 1:
            continue
        if _uid_in_ancestor(repo, ancestor, roots, uid):
            continue
        mine_path, theirs_path = local_new[0], remote_new[0]
        mine_t, _ = _text(_read_at(repo, local, mine_path))
        theirs_t, _ = _text(_read_at(repo, tip, theirs_path))
        if _identity(mine_t) == _identity(theirs_t):
            blobs = {
                "base": _NONE_BLOB,
                "local": _blob_at(repo, local, mine_path) or _NONE_BLOB,
                "remote": _blob_at(repo, tip, theirs_path) or _NONE_BLOB,
            }
            _merge_one_page(
                theirs_path,
                None,
                mine_t,
                theirs_t,
                True,
                _read_at(repo, tip, theirs_path),
                specs,
                blobs,
                repo,
                final,
                held,
                page_lines,
                both_pages,
            )
            final[mine_path] = None
            continue
        new = generate_uid()
        while new in used:
            new = generate_uid()
        used.add(new)
        _remint(repo, revs, local_changed, uid, mine_path, new, roots, final, both_pages)
        reminted.append((uid, new))
    return reminted


# ---------------------------------------------------------------------------
# Sections 6.3 and 6.4: the held-page decision (athenaeum#2995)
# ---------------------------------------------------------------------------


class HeldDecisionRefused(ValueError):
    """A held-page decision could not be answered; nothing was written.

    ``code`` is one of ``no_decision``, ``not_pending``, ``not_allowed``,
    ``bad_answer``, ``stale``, ``unavailable``, ``invalid_text``,
    ``held_for_privacy`` (the text has a value nobody cleared) or ``no_compile`` (the store
    does not grant this install compile, so its page is not written from here).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _refused_for_grant(exc: AccessDenied, store_id: str, decision_id: str) -> HeldDecisionRefused:
    """What an operator reads when the open store refuses the answer's write."""
    return HeldDecisionRefused(
        "no_compile",
        f"the answer to decision {decision_id} was refused and nothing was written: "
        f"{store_id} does not grant this install compile ({exc.reason or exc}). "
        f"Ask the owner of {store_id} to grant compile in its _store/access.yaml, "
        "or answer from an install that holds it.",
    )


_BLOB_RE = re.compile(r"^[0-9a-f]{40,64}$")


def make_held_filer(
    repo: Path,
    roots: tuple[PageRoot, ...],
    *,
    store: storage.StorageFacade,
    store_id: str,
    mounts: Mapping[str, Path] | None = None,
    asserter: Mapping[str, object] | None = None,
) -> HeldFiler:
    """The filer that opens a ``held-page`` decision in *store_id*'s own queue.

    The decision names the uid, the contested units, the reason codes and the base,
    local and remote blob ids; it quotes only this store's page (title and gist of
    the version that stays published). Filing is idempotent: a pending decision for
    the same uid and the same local and remote blobs is returned, not duplicated.
    A refusal or a write error is logged and returns ``None``; it never stops a sync.
    """
    page_roots = {r.rel.strip("/") for r in roots}
    queue_store = store

    def relative_to_root(path: str) -> str:
        parent = _page_dir(path)
        if parent in page_roots and parent:
            return PurePosixPath(path).relative_to(parent).as_posix()
        return path

    def file(item: HeldItem, title: str, gist: str) -> str | None:
        try:
            for rec in load_queue(queue_store, store_id):
                d = rec.get("detail") or {}
                if (
                    rec.get("kind") == DECISION_KIND_HELD_PAGE
                    and rec.get("disposition") == "pending"
                    and d.get("uid") == item.uid
                    and d.get("local") == item.local
                    and d.get("remote") == item.remote
                ):
                    return str(rec["id"])
            stale = [
                str(rec["id"])
                for rec in load_queue(queue_store, store_id)
                if rec.get("kind") == DECISION_KIND_HELD_PAGE
                and rec.get("disposition") == "pending"
                and (rec.get("detail") or {}).get("uid") == item.uid
            ]
            record = file_decision(
                queue_store,
                store_id=store_id,
                question=(
                    f"Two installs changed the page {item.uid} and the librarian could not "
                    "settle it. The version already published stays on the page until you "
                    "answer. Keep the published version, take this install's version, or "
                    "supply a merged text."
                ),
                pages=[PageQuote(store_id, item.uid, title, gist, relative_to_root(item.path))],
                kind=DECISION_KIND_HELD_PAGE,
                mounts=mounts,
                asserter=asserter,
                detail={
                    "uid": item.uid,
                    "path": item.path,
                    "units": list(item.units),
                    "reasons": list(item.reasons),
                    "base": item.base,
                    "local": item.local,
                    "remote": item.remote,
                    "answers": list(HELD_ANSWERS),
                },
            )
            # The page was held again on a newer remote or local version: the earlier
            # pending decision for it can no longer be answered (it would be stale), so
            # the new one replaces it.
            for old in stale:
                resolve_decision(
                    queue_store, store_id=store_id, decision_id=old, disposition="superseded"
                )
            return str(record["id"])
        except (StoreDecisionRefused, OSError, KeyError, storage_local.LocalRefusal) as exc:
            # A refused store write (an unbound filer, athenaeum#3646) is logged like any
            # other filing failure: the filer never stops a sync.
            log.warning(
                "athenaeum sync: held page %s not filed as a decision: %s",
                item.uid,
                type(exc).__name__,
            )
            return None

    return file


def answer_held_decision(
    repo_view: DirView,
    store: storage.StorageFacade,
    *,
    store_id: str,
    decision_id: str,
    answer: str,
    text: str | None = None,
    mounts: Mapping[str, Path] | None = None,
    asserter: Mapping[str, object] | None = None,
) -> str:
    """Apply a person's answer to a held page as one ordinary new commit; return its SHA.

    *answer* is ``keep-remote`` (the published version, as it already stands),
    ``take-local`` (this install's version, read from history by its blob id) or
    ``merged`` (the *text* supplied). The page must still be at the published
    version it was held at; otherwise the decision is ``stale`` and nothing is
    written. The commit carries the decision id and blob ids only, and the decision
    is closed after it. Raises :class:`HeldDecisionRefused` with nothing written.

    The write runs under the store that owns the page (athenaeum#3864): a store that
    does not grant this install compile refuses it, as :class:`HeldDecisionRefused`
    with code ``no_compile``.

    *repo_view* is the view of the git working tree the page is in
    (``storage.dir_view(<repository folder>)``); the decision's page path is relative
    to it. A path raises :class:`TypeError` (athenaeum#3919).
    """
    if not isinstance(repo_view, DirView):
        raise TypeError(
            "answer_held_decision takes the view of the page's git working tree, "
            "storage.dir_view(<repository folder>), not a path (athenaeum#3919)"
        )
    with open_store_scope(store.directory()):
        return _answer_held_decision(
            repo_view,
            store,
            store_id=store_id,
            decision_id=decision_id,
            answer=answer,
            text=text,
            mounts=mounts,
            asserter=asserter,
        )


def _put_back(pages: Any, rel: str, before: bytes) -> None:
    """Write a page's earlier text again after a failure, which the caller then reports.

    One that is held (athenaeum#4002) stays as answered; its earlier text is the published
    version in history.
    """
    with contextlib.suppress(HeldPublicWrite):
        pages.put(rel, before)


def _answer_held_decision(
    repo_view: DirView,
    store: storage.StorageFacade,
    *,
    store_id: str,
    decision_id: str,
    answer: str,
    text: str | None = None,
    mounts: Mapping[str, Path] | None = None,
    asserter: Mapping[str, object] | None = None,
) -> str:
    """The body of :func:`answer_held_decision`, run under the open store."""
    rec = next((r for r in load_queue(store, store_id) if r.get("id") == decision_id), None)
    if rec is None:
        raise HeldDecisionRefused("no_decision", f"no decision {decision_id} in {store_id}'s queue")
    if rec.get("kind") != DECISION_KIND_HELD_PAGE or rec.get("disposition") != "pending":
        raise HeldDecisionRefused(
            "not_pending", f"{decision_id} is not a pending held-page decision"
        )
    if mounts is not None and "answer" not in _rights(
        store_id, mounts, asserter, load=_load_trusted_declaration
    ):
        raise HeldDecisionRefused("not_allowed", f"this install may not answer for {store_id}")
    if answer not in HELD_ANSWERS:
        raise HeldDecisionRefused("bad_answer", f"answer must be one of {', '.join(HELD_ANSWERS)}")
    detail = rec.get("detail") or {}
    rel = str(detail.get("path") or "")
    pure = PurePosixPath(rel)
    if not rel or pure.is_absolute() or ".." in pure.parts:
        raise HeldDecisionRefused("unavailable", "the decision names no usable page path")
    remote, local = str(detail.get("remote", "")), str(detail.get("local", ""))
    repo = repo_view.root
    handle = _handle(repo, None)
    pages = repo_view.pages
    if answer == ANSWER_MERGED:
        if text is None:
            raise HeldDecisionRefused("invalid_text", "the merged answer needs a text")
        why = validate_page_text(text)
        if why is not None or _uid_of(text) != detail.get("uid"):
            raise HeldDecisionRefused(
                "invalid_text", f"the merged text is not usable: {why or 'uid'}"
            )
        data = text.encode("utf-8")
    else:
        wanted = remote if answer == ANSWER_KEEP_REMOTE else local
        # Filtered (path=rel, athenaeum#3127): wanted is a committed page blob, and
        # `data` is compared with and written over the checkout file.
        if handle is None:
            raise HeldDecisionRefused("unavailable", "the pages are not in a git repository")
        found = handle.read_blob(wanted, path=rel) if _BLOB_RE.match(wanted) else None
        if found is None:
            raise HeldDecisionRefused("unavailable", f"the {answer} version is not in history")
        data = found
    if handle is None:
        raise HeldDecisionRefused("unavailable", "the pages are not in a git repository")
    try:
        before = pages.read(rel)
    except (BackendKeyError, storage_local.LocalRefusal) as exc:
        raise HeldDecisionRefused("unavailable", f"{rel} cannot be read as a page") from exc
    current = handle.content_id(rel) if before is not None else _NONE_BLOB
    if current != remote:
        if current == handle.content_id_of(data):
            # A retry after the commit landed but closing the decision failed: the page
            # already holds the answered text, so only the closing is left.
            try:
                resolve_decision(
                    store,
                    store_id=store_id,
                    decision_id=decision_id,
                    disposition=f"answered-{answer}",
                )
            except AccessDenied as exc:
                raise _refused_for_grant(exc, store_id, decision_id) from exc
            return handle.head() or ""
        raise HeldDecisionRefused(
            "stale", f"{rel} is no longer at the published version this decision was filed against"
        )
    if before is None:
        raise HeldDecisionRefused("unavailable", f"{rel} is not in the working tree")
    try:
        pages.put(rel, data)
    except AccessDenied as exc:
        raise _refused_for_grant(exc, store_id, decision_id) from exc
    except HeldPublicWrite as exc:
        raise HeldDecisionRefused("held_for_privacy", str(exc)) from exc
    message = (
        f"athenaeum sync: settle held page {detail.get('uid')} ({answer})\n\n"
        f"Athenaeum-Decision: {decision_id} answer={answer} "
        f"base={detail.get('base', _NONE_BLOB)} local={local} remote={remote} "
        f"result={handle.content_id_of(data)}\n"
    )
    try:
        commit = handle.commit_paths([rel], message, allow_empty=True)
    except HistoryError:
        _put_back(pages, rel, before)
        raise
    if commit is None:
        _put_back(pages, rel, before)
        raise HeldDecisionRefused("unavailable", "the pages are not in a git repository")
    resolve_decision(
        store, store_id=store_id, decision_id=decision_id, disposition=f"answered-{answer}"
    )
    return commit


# ---------------------------------------------------------------------------
# Section 4.3: validation before the merge commit is written
# ---------------------------------------------------------------------------


def validate_page_text(text: str) -> str | None:
    """Why *text* may not be pushed as a page, or ``None`` when it may.

    The frontmatter must parse with ``uid``, ``type`` and ``name``, and no line may
    open or close a conflict marker.
    """
    meta, _body = parse_frontmatter(text)
    if not isinstance(meta, dict) or not meta:
        return "frontmatter-unparseable"
    for key in ("uid", "type", "name"):
        if not str(meta.get(key) or "").strip():
            return f"missing-{key}"
    for line in text.splitlines():
        if line.startswith(("<<<<<<<", ">>>>>>>")) and line[7:8] in ("", " "):
            return "conflict-marker"
    return None


def _validate(
    repo: Repository,
    local: str,
    tip: str,
    final: dict[str, bytes | None],
    both_pages: dict[str, tuple[str, bytes | None, str | None, str | None]],
    held: list[HeldItem],
    page_lines: list[tuple[str, str]],
    roots: tuple[PageRoot, ...],
    config: Mapping[str, Any] | None,
) -> None:
    """Hold, with the remote version kept, every both-sides page that fails §4.3."""
    surfaces = {r.rel.strip("/"): r.surface for r in roots}
    ranked = any(surface_visibility(r.surface, dict(config) if config else None) > 0 for r in roots)
    index = _link_index(repo, local, tip, final, roots) if ranked else {}
    for path, (uid, data, _mine, theirs_t) in both_pages.items():
        if data is None or data == _read_at(repo, tip, path):
            continue  # nothing is added to what the remote already holds
        text = data.decode("utf-8", errors="replace")
        why = validate_page_text(text)
        if why is None and ranked:
            why = _boundary_violation(path, text, surfaces, index, config)
        if why is None:
            continue
        remote_bytes = _read_at(repo, tip, path)
        final[path] = remote_bytes
        reasons = (why,)
        blobs = {
            "base": _NONE_BLOB,
            "local": _blob_at(repo, local, path) or _NONE_BLOB,
            "remote": _blob_at(repo, tip, path) or _NONE_BLOB,
        }
        held.append(_held_page(reasons, uid, blobs, path))
        for i, (line_uid, _rest) in enumerate(page_lines):
            if line_uid == (uid or "unknown"):
                page_lines[i] = (line_uid, _held_line(blobs, reasons, blobs["remote"]))
                break


def _page_dir(path: str) -> str:
    parent = str(PurePosixPath(path).parent)
    return "" if parent == "." else parent


def _link_index(
    repo: Repository,
    local: str,
    tip: str,
    final: Mapping[str, bytes | None],
    roots: tuple[PageRoot, ...],
) -> dict[str, str]:
    """Link-target name (uid, file name, stem) to its page path, over the merged tree."""
    index: dict[str, str] = {}
    paths: set[str] = set()
    for root in roots:
        paths.update(p for p in repo.list_paths_at(local, root.rel) if p.endswith(".md"))
    paths.update(p for p, data in final.items() if data is not None and p.endswith(".md"))
    for path in sorted(paths):
        if path in final and final[path] is None:
            continue
        data = final[path] if path in final else _read_at(repo, local, path)
        text, _ok = _text(data)
        pure = PurePosixPath(path)
        for key in (pure.name, pure.stem, _uid_of(text)):
            if key:
                index.setdefault(key, path)
    return index


def _boundary_violation(
    path: str,
    text: str,
    surfaces: Mapping[str, str],
    index: Mapping[str, str],
    config: Mapping[str, Any] | None,
) -> str | None:
    cfg = dict(config) if config else None
    source = surfaces.get(_page_dir(path), "wiki")
    meta, body = parse_frontmatter(text)
    if not isinstance(meta, dict):
        return None
    for _kind, ref in extract_link_refs(meta, body):
        target = index.get(ref) or index.get(PurePosixPath(ref).stem)
        if target is None:
            continue
        if link_forbidden(source, surfaces.get(_page_dir(target), "wiki"), cfg):
            return "store-boundary-link"
    return None


# ---------------------------------------------------------------------------
# Which repositories of a deployment sync, and in which mode
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RepoSyncPlan:
    """One syncable git repository of the store, with the mode this install acts on."""

    repo: Path
    label: str  # the surface names held in it, joined by a comma
    branch: str | None
    decision: SyncModeDecision
    settings: SyncSettings


def _same_directory(a: Path, b: Path) -> bool:
    return storage_local.probe(a).resolved == storage_local.probe(b).resolved


def _current_branch(repo: Path) -> str | None:
    handle = repository(repo)
    return None if handle is None else handle.current_branch()


def plan_repo_syncs(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
) -> list[RepoSyncPlan]:
    """One plan per git repository that holds a writable surface and has a remote.

    The declaration is the first one found at a writable surface's root
    (``_store/access.yaml``), read through this install's pin
    (:func:`athenaeum.access.arrival.trusted_declaration`), never the file as it arrived by
    sync; this applies to every store, whether or not its policy block says ``held``. The
    local narrowing is the most restrictive
    ``sync_mode`` among the repository's adapters. A repository with no
    declaration resolves to ``fast_forward``, so a caller acts only on the plans
    whose ``decision.integrate`` is true and reports ``decision.local_ignored``.
    """
    root_path = store.directory()
    opened = open_history_store(config, root_path)
    adapters = available_adapters(config)
    # The same remote and branch the fast-forward sync uses (review on PR
    # athenaeum#2983): ``librarian.push_remote`` for every repository, and
    # ``librarian.push_branch`` for the knowledge repository only; a separate
    # surface repository syncs its own checked-out branch.
    remote = resolve_push_remote(config)
    knowledge_branch = resolve_push_branch(config)
    read_only = opened.read_only_surfaces()
    plans: list[RepoSyncPlan] = []
    for repo, surfaces in opened.versioned_surface_repos().items():
        writable = [s for s in surfaces if s not in read_only]
        if not writable or not opened.capabilities_for(writable[0]).has_remote:
            continue
        roots: list[PageRoot] = []
        raw_roots: list[tuple[str, str]] = []  # where a surface's raw items land (not pages)
        declaration: StoreDeclaration | StoreDeclarationInvalid | None = None
        local_modes: set[str] = set()
        for name in writable:
            adapter = adapters[name]
            root = adapter.resolve_root(root_path)
            try:
                rel = (
                    storage_local.probe(root).resolved.relative_to(storage_local.probe(repo).resolved)
                ).as_posix()
            except ValueError:
                continue
            roots.append(PageRoot("" if rel == "." else rel, name))
            if name == DEFAULT_ADAPTER_NAME:
                # The default location keeps its raw items in ``raw/`` beside its ``wiki/``
                # page root, not under it (athenaeum#3300).
                try:
                    raw_rel = (
                        storage_local.probe(
                            root_path / storage.KNOWLEDGE_ROOT_LAYOUT["raw"].directory
                        ).resolved.relative_to(
                            storage_local.probe(repo).resolved
                        )
                    ).as_posix()
                except ValueError:
                    pass
                else:
                    raw_roots.append(("" if raw_rel == "." else raw_rel, name))
            if declaration is None:
                declaration = _load_trusted_declaration(root)
            if adapter.sync_mode:
                local_modes.add(adapter.sync_mode)
        local = (
            MODE_FAST_FORWARD
            if MODE_FAST_FORWARD in local_modes
            else (MODE_INTEGRATE if local_modes else None)
        )
        decision = resolve_sync_mode(declaration, local)
        plans.append(
            RepoSyncPlan(
                repo=repo,
                label=",".join(writable),
                branch=(
                    knowledge_branch
                    if knowledge_branch and _same_directory(repo, root_path)
                    else _current_branch(repo)
                ),
                decision=decision,
                settings=SyncSettings(
                    page_roots=tuple(roots),
                    config=config,
                    remote=remote,
                    arrival=access.arrival.arrival_checker(
                        config,
                        root_path,
                        [(r.rel, r.surface) for r in roots] + raw_roots,
                    ),
                ),
            )
        )
    return plans
