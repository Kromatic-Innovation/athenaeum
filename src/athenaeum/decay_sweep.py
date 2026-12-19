# SPDX-License-Identifier: Apache-2.0
"""Deterministic decay sweep for expired ``bucket: daily`` wiki pages (issue athenaeum#904, AC6).

The other half of athenaeum#904's decay-bucket slice: intake/`remember()`/shape-rules
can tag a page ``bucket: daily`` and suggest a ``valid_until`` (`athenaeum.models`,
`athenaeum.mcp_server.remember_write`, `athenaeum.rules`); recall's currency
ranking (`athenaeum.mcp_server._is_deprioritized_for_currency`) deprioritizes
an EXPIRED one so it stops competing with current facts. This module is the
THIRD leg: a periodic, **fully deterministic, zero-LLM-call** sweep that
actually removes an expired daily-bucket page from the live wiki tree —
"a rapidly-overwritten daily status collapses to its latest value plus its
history, instead of N stale pages competing in recall" (issue text).

**No LLM calls — structurally, not just in practice.** Every function in this
module has NO ``client``/``provider``/model parameter anywhere in its
signature — there is nothing here for an LLM call to hang off of. Contrast
with :mod:`athenaeum.merge`'s C4 contradiction detector or the reasoning
tiers, which thread an explicit ``client: LLMBackend | None`` through their
call chains; this module has no such parameter because it makes no such
call. ``tests/test_decay_sweep.py::TestNoLLMCalls`` asserts this via
``inspect.signature``.

**Archive (removal), not tombstone.** AC6 says "archives or tombstones" — this
module picks removal from the tree, for three reasons:

1. It is the EXISTING precedent this codebase already uses for exactly this
   shape of removal (:func:`athenaeum.retire`'s move-then-retire pass,
   :func:`athenaeum.corrections.retire_batch`, and the freshest example,
   :func:`athenaeum.pending_merges._apply_fold_into_existing`, brought up to
   the two-commit convention in athenaeum#947). Following it here, rather than
   inventing a tombstone shape, is what "do not invent a new one" (the
   athenaeum#904 design brief) asks for.
2. A tombstone (an in-tree stub page, e.g. ``archived: true``) would still be
   a candidate row for the FTS5/vector/keyword index and would need its own
   new filtering logic threaded through every recall backend to keep it from
   ever surfacing as a hit — exactly the "second storage surface" /
   parallel-mechanism sprawl the issue's Out of scope section forbids ("Same
   wiki, marked differently — there is no second store").
3. "Collapses to its latest value plus history" (the issue's own framing
   of the intended effect) literally describes removal-from-tree +
   recoverable history, not an in-tree marker.

**Recovery is the undo area, within the window.** Before a page is removed it is
copied into the shared rolling undo area (:func:`athenaeum.storage.put_undo`, the same
on a git store, a synced folder and a plain directory); a copy that cannot be written
leaves every page in place. Within the undo window
(``librarian.undo_window_days``) a swept page comes back with
:func:`athenaeum.storage.restore_undo`; after it, recovery is through the storage
medium (a git store's own history, the synced folder's version history, a backup). The
sweep has no restore command of its own. On a git store the removal is also the
two-commit shape of :func:`athenaeum.pending_merges._apply_fold_into_existing`: Commit A
snapshots the kill-list's CURRENT on-disk content before anything is touched, Commit B
is the removal commit. That history is the medium's own backup, no longer a gate:
:func:`apply_sweep` does not refuse on a store without a repository.

**Sweep ledger (issue athenaeum#969, reconciling athenaeum#904 with the memory
model).** The two-commit pattern above is *recoverability*, not a ledger —
"zero destructive operations without a ledger entry" needs its own durable,
append-only record, sibling in shape to :mod:`athenaeum.push_metrics`'s
``_push_records.jsonl`` (append-only JSONL). It is in the ``ledgers`` namespace of
the install's store (``wiki/_decay_sweep_records.jsonl``), so it travels with the
store; a ledger object is never a page and never enters the recall index. It moved
there from the cache dir in athenaeum#3662; ``athenaeum storage migrate`` moves an
older install's file. :func:`apply_sweep` writes one
:class:`SweepLedgerRecord` per kill-list page — which page, why (bucket +
``valid_until``), the sweep timestamp, and the RECOVERING commit SHA (on a
git store the commit whose tree still holds the page's full content, i.e. ``HEAD``
right after Commit A / its no-op; the empty string on a store with no repository) — via
:func:`write_sweep_ledger`, and does so **before** the removal ever runs. A
ledger-write failure is never swallowed: it
aborts the sweep before the removal, so a page can never be archived without a
durable record of why (see :func:`write_sweep_ledger`'s docstring for why
this, unlike :func:`athenaeum.push_metrics.record_push`, must not be
best-effort). "That-and-why, never content" — the ledger records metadata
about the archival, never the page's body text.

**Sweeps ONLY expired ``daily``-bucket pages** (AC6 is explicit). ``weekly``/
``durable``/unbucketed pages are never touched — this module has no code
path that can select one. "Expired" reuses the EXISTING athenaeum#308
:func:`athenaeum.models.valid_until_expired` predicate — the same one recall's
currency ranking uses — never a parallel validity concept.

Layering: L4 domain/pipeline, mirroring :mod:`athenaeum.auto_memory_prune`
exactly (dry-run-by-default report + separate apply, an undo copy before every
removal, one labeled commit pair on a git store).
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.clock import now_iso
from athenaeum.contact_record_fold import (
    REASON_PAGE_REMOVED,
    settle_removed_uid_records_after_removal,
)
from athenaeum.models import EntityIndex, parse_bucket, parse_frontmatter, valid_until_expired
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    HistoryError,
    Repository,
    dir_view,
    has_repository,
    local,
    put_undo_for_path,
    read_file,
    repository,
    undo_operation,
)
from athenaeum.verdicts import _wiki_arg  # the store when it names its default wiki

log = logging.getLogger(__name__)

#: The ledger's name in the store's ``ledgers`` namespace. A ledger object is never a
#: page of the corpus and never enters the recall index (issue athenaeum#969: "a
#: durable, machine-readable location outside the wiki corpus").
SWEEP_LEDGER_FILENAME = "_decay_sweep_records.jsonl"

#: Schema version stamped on every sweep-ledger record.
SWEEP_LEDGER_SCHEMA_VERSION = 1

#: What reading a page can raise short of a bug: the filesystem, a bad encoding, or a
#: storage refusal. A page that raises one of these reads as unreadable.
_READ_ERRORS = (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError)


def _read_text(path: Path) -> str:
    """The text of the page at *path*, as ``Path.read_text`` gave it (universal newlines).

    Raises :class:`FileNotFoundError` for a missing page and the errors of
    :data:`_READ_ERRORS` otherwise.
    """
    raw = read_file(path)
    if raw is None:
        raise FileNotFoundError(f"no such file: {path}")
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _repository_at(root: Path) -> Repository | None:
    """The repository whose top level is exactly *root*, or ``None``.

    A parent's repository does not count: archival is git-only for recoverability, and a
    store root that is not itself a repository has none.
    """
    return repository(root) if has_repository(root) else None


def _put_undo_copies(
    store: storage.StoreArg | None,
    rel_paths: list[str],
    config: dict[str, Any] | None,
    cache_dir: Path | str | None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> str | None:
    """Copy each of *rel_paths* into the shared undo area; an error message on failure.

    The copies are read through a store facade (athenaeum#3618), so a page on any
    storage medium has one. A failure here means the caller removes nothing.

    The facade is private to this call and closed before it returns (athenaeum#4070): a live facade
    gates every repository operation that touches its locations, and the commits that
    follow must be gated exactly as they were before an undo copy existed, not by a
    handle this function happened to leave open.
    """
    from athenaeum.storage import close_facade, load_config, open_facade

    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    base = os.path.abspath(storage.legacy_path(res, "knowledge_root"))
    error: str | None = None
    opened = open_facade(config if config is not None else load_config(Path(base)), Path(base))
    try:
        for rel in rel_paths:
            try:
                put_undo_for_path(opened, os.path.join(base, rel), cache_dir=cache_dir)
            except Exception as exc:  # noqa: BLE001 — any failure to copy must keep the page
                error = (
                    f"{rel}: undo copy could not be written ({type(exc).__name__}): {exc} "
                    "- nothing was removed"
                )
                break
    finally:
        close_facade(opened)
    return error


@dataclass
class SweepCandidate:
    """One expired ``bucket: daily`` page slated for archival, with its reason.

    ``bucket``/``valid_until`` (issue athenaeum#969) carry the same "why" the
    human-readable *reason* string already states, structured for the sweep
    ledger — never parsed back out of *reason* at ledger-write time.

    ``route`` (issue athenaeum#1116 AC3): ``"archive"`` (the original,
    default behavior — git-rm) or ``"off-corpus"`` when the active retention
    pack is authoritative for this page's ``(memory_class, data_class)`` and
    resolves to an erasure-class action (``store-off-corpus`` /
    ``refuse-write``) — see :func:`build_sweep_report`'s docstring.
    """

    path: Path
    reason: str
    bucket: str = "daily"
    valid_until: str | None = None
    route: str = "archive"


@dataclass
class SweepReport:
    """Outcome of a sweep pass (dry-run or apply)."""

    kill: list[SweepCandidate] = field(default_factory=list)
    retained: list[tuple[Path, str]] = field(default_factory=list)
    scanned: int = 0
    applied: bool = False
    committed: bool = False
    errors: list[str] = field(default_factory=list)
    #: Issue athenaeum#1116 AC3: pages routed to the off-corpus surface rather
    #: than git-rm archived, because the active retention pack is
    #: authoritative for their ``(memory_class, data_class)`` pair. Disjoint
    #: from ``kill`` (`apply_sweep` never git-rms one of these AS a plain
    #: archive — see that function).
    routed_off_corpus: list[SweepCandidate] = field(default_factory=list)
    #: Pages an ``always`` relevance-policy rule protects (athenaeum#3152):
    #: skipped, neither archived nor routed off-corpus. ``(path, rule label)``.
    protected: list[tuple[Path, str]] = field(default_factory=list)
    #: Erasure-class pages refused because no off-corpus surface is configured
    #: (athenaeum#3526): neither swept, archived nor routed. ``(path, reason)``.
    #: Kept apart from ``errors`` so a standing refusal does not fail every run or skip
    #: the recall-index rebuild; the CLI prints the list.
    refused: list[tuple[Path, str]] = field(default_factory=list)


@dataclass
class SweepLedgerRecord:
    """One archived-page ledger row (issue athenaeum#969, AC1).

    "That-and-why, never content": every field is an identifier, a
    classification token, or a timestamp — never the page's body text.
    """

    page: str
    bucket: str
    valid_until: str | None
    swept_at: str
    recovering_commit: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": SWEEP_LEDGER_SCHEMA_VERSION,
            "page": self.page,
            "bucket": self.bucket,
            "valid_until": self.valid_until,
            "swept_at": self.swept_at,
            "recovering_commit": self.recovering_commit,
        }


def discover_daily_bucket_pages(
    store: storage.StoreArg | None = None, *, wiki_root: storage.LegacyWikiRoot = None
) -> list[Path]:
    """Return sorted wiki pages carrying ``bucket: daily`` in frontmatter.

    Shallow scan (mirrors :mod:`athenaeum.auto_memory_prune`'s ``wiki/*.md``
    convention) — the underscore-prefixed operational subtree
    (``_pending_questions.md`` etc.) is never a candidate.
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_path = storage.legacy_path(res, "wiki_root")
    view = dir_view(wiki_path)
    if not view.present():
        return []
    candidates: list[Path] = []
    for found in view.files.list("", recursive=False, pattern="*.md"):
        path = wiki_path / found.key.name
        if path.name.startswith("_"):
            continue
        try:
            text = _read_text(path)
        except _READ_ERRORS:
            continue
        meta, _body = parse_frontmatter(text)
        if parse_bucket(meta) == "daily":
            candidates.append(path)
    return candidates


def build_sweep_report(
    store: storage.StoreArg | None = None,
    *,
    as_of: date | None = None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
    wiki_root: storage.LegacyWikiRoot = None,
    config: dict[str, Any] | None = None,
) -> SweepReport:
    """Classify every ``bucket: daily`` page into kill vs retained (issue athenaeum#904, AC6).

    A page joins the kill-list only when it is BOTH ``bucket: daily`` AND
    expired (:func:`athenaeum.models.valid_until_expired` against *as_of*,
    default today) — a daily-bucket page with no ``valid_until`` (or one not
    yet passed) is retained, exactly matching the fail-open athenaeum#308 posture
    ("absent valid_until => open upper bound => currently valid").

    **Pack authority (issue athenaeum#1116 AC3, `docs/design/provenance-shape.md`
    §8.8).** When a page's frontmatter names BOTH ``memory_class`` and
    ``data_class`` (the latter is not written by any shipped write path as
    of this issue — this is the extension point for whenever one starts
    stamping it, e.g. after an AC1/AC2 off-corpus routing decision), the
    active retention pack is consulted (:func:`athenaeum.erasure.reconcile_bucket_daily_with_pack`)
    BEFORE the independent ``bucket: daily`` / ``valid_until`` logic above
    runs at all. When the pack resolves an erasure-class action
    (``store-off-corpus`` / ``refuse-write`` —
    :meth:`athenaeum.erasure.RetentionRule.is_erasure_class`), the page is
    pack-authoritative and joins ``routed_off_corpus`` regardless of
    ``valid_until`` — placement, not expiry, is what that action means (a
    page that must never live in the ordinary corpus does not get to wait
    out its ``valid_until`` there first). A period-bearing action
    (``delete-after``/``retain-until``) does NOT change this function's
    behavior: §8.8 is explicit that a pack's ``delete-after`` period is "the
    same window ``bucket: daily``'s ``valid_until`` already encodes today...
    packs do not introduce a second expiry clock", so such a page falls
    through to the existing ``valid_until_expired`` check unchanged, same as
    a page with no ``data_class`` at all.

    **Refusal (operator ruling, athenaeum#3526).** Routing needs a real off-corpus
    surface (:func:`athenaeum.storage.off_corpus_configured` against
    *knowledge_root*, default the parent of the wiki directory, and *config*).
    When none is configured, an erasure-class page is refused: it is not swept,
    not archived and not routed, it stays where it is, and ``report.refused``
    names it (not ``report.errors``, so it does not fail the run).
    It used to fall back to the ``valid_until`` logic, which archived an
    erasure-class page into git history. A page the pack does not call
    erasure-class is unaffected, configured or not.

    Makes ZERO LLM calls — no ``client``/model parameter exists on this
    function to make one with (see module docstring).
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_path = storage.legacy_path(res, "wiki_root")
    if knowledge_root is not None:
        kres = storage.merge_legacy(None, knowledge_root=knowledge_root)
        kroot = storage.legacy_path(kres, "knowledge_root")
    else:
        kroot = wiki_path.parent
    off_corpus_configured = storage.off_corpus_configured(config, kroot)

    from athenaeum.relevance_policy import RelevancePolicyError, load_relevance_policy

    report = SweepReport()
    try:
        policy = load_relevance_policy(res.store, location=res.location)
    except RelevancePolicyError as exc:
        # Fail closed: with an unreadable policy nothing may be proposed for removal.
        report.errors.append(f"relevance policy invalid - nothing swept: {exc}")
        return report
    for path in discover_daily_bucket_pages(_wiki_arg(res, wiki_path)):
        report.scanned += 1
        try:
            text = _read_text(path)
        except _READ_ERRORS as exc:
            report.errors.append(f"{path.name}: unreadable ({exc})")
            report.retained.append((path, "unreadable - retained for safety"))
            continue
        meta, _body = parse_frontmatter(text)

        # athenaeum#3152: an `always` rule protects the page from every removal
        # below (archive and off-corpus routing alike).
        from athenaeum.relevance_policy import protecting_rule

        protector = protecting_rule(policy, meta)
        if protector is not None:
            report.protected.append(
                (path, f"protected by rule {protector.number} (line {protector.line}): "
                       f"{protector.describe()}")
            )
            continue

        memory_class = meta.get("memory_class")
        data_class = meta.get("data_class")
        if isinstance(memory_class, str) and isinstance(data_class, str):
            from athenaeum.erasure import (
                RetentionPackError,
                reconcile_bucket_daily_with_pack,
                resolve_active_retention_pack,
            )

            try:
                pack = resolve_active_retention_pack(config)
            except RetentionPackError as exc:
                if off_corpus_configured:
                    raise
                # Nothing can be classified, so nothing erasure-class may be swept
                # or archived as ordinary: retained, reported (athenaeum#3526).
                report.refused.append(
                    (path, f"retention pack unusable - retained for safety: {exc}")
                )
                continue
            rule = reconcile_bucket_daily_with_pack(
                memory_class=memory_class, data_class=data_class, pack=pack
            )
            if rule.is_erasure_class():
                if not off_corpus_configured:
                    # Operator ruling (athenaeum#3526): refuse. An erasure-class page
                    # with no off-corpus location is neither routed nor swept: it
                    # stays where it is and the refusal is reported.
                    msg = (
                        f"{path.name}: erasure-class (memory_class={memory_class!r}, "
                        f"data_class={data_class!r}, retention pack {pack.name!r}: "
                        f"{rule.action}) but no off-corpus surface is configured "
                        "(off_corpus.enabled=false) - refused, not swept"
                    )
                    log.error("erasure-class-refused: %s", msg)
                    report.refused.append((path, msg.split(": ", 1)[1]))
                    continue
                report.routed_off_corpus.append(
                    SweepCandidate(
                        path,
                        f"retention pack {pack.name!r} authoritative for "
                        f"(memory_class={memory_class!r}, data_class={data_class!r}): "
                        f"{rule.action}",
                        bucket="daily",
                        valid_until=(
                            str(meta["valid_until"]) if meta.get("valid_until") else None
                        ),
                        route="off-corpus",
                    )
                )
                continue

        if valid_until_expired(meta, as_of):
            raw_valid_until = meta.get("valid_until")
            reason = f"bucket: daily, expired (valid_until={raw_valid_until!r})"
            report.kill.append(
                SweepCandidate(
                    path,
                    reason,
                    bucket="daily",
                    valid_until=str(raw_valid_until) if raw_valid_until else None,
                )
            )
        else:
            report.retained.append((path, "bucket: daily, not yet expired"))
    return report


def write_sweep_ledger(records: list[SweepLedgerRecord], *, store: Any) -> None:
    """Append *records* to *store*'s durable sweep ledger. Raises on failure.

    Deliberately NOT best-effort, unlike every other ledger writer in this
    codebase (:func:`athenaeum.push_metrics.record_push`,
    :func:`athenaeum.push_metrics.record_reference_result`): those protect a
    live, non-destructive read path from ever breaking because telemetry
    failed to write. This ledger sits upstream of a DESTRUCTIVE operation
    (:func:`apply_sweep`'s ``git rm``) — issue athenaeum#969 AC1 requires the
    sweep to REFUSE to archive when the ledger write fails, which is only
    possible if the failure propagates to the caller instead of being logged
    and swallowed. Callers that want best-effort semantics must catch this
    themselves; :func:`apply_sweep` deliberately does not.
    """
    lines = "".join(
        json.dumps(rec.to_dict(), separators=(",", ":")) + "\n" for rec in records
    )
    if not lines:
        return
    store.ledgers.append(SWEEP_LEDGER_FILENAME, lines.encode("utf-8"))


def read_sweep_ledger(store: Any) -> list[dict[str, Any]]:
    """Every record of *store*'s sweep ledger, oldest first.

    A torn or malformed line is skipped; a store with no ledger yet has none.
    """
    if store.ledgers.meta(SWEEP_LEDGER_FILENAME) is None:
        return []
    text = store.ledgers.read(SWEEP_LEDGER_FILENAME).decode("utf-8", errors="replace")
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


@dataclass
class TwoCommitArchiveResult:
    """Outcome of :func:`archive_via_two_commit_git_rm`."""

    committed: bool = False
    recovering_commit: str | None = None
    errors: list[str] = field(default_factory=list)


# One undo copy per object this operation replaces: the explicit copy filed below is
# the operation's copy, so the storage layer does not file a second (athenaeum#3790).
@undo_operation()
def archive_via_two_commit_git_rm(
    store: storage.StoreArg | None,
    rel_paths: list[str],
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
    snapshot_message: str,
    archive_message: str,
    before_remove: Callable[[str], str | None] | None = None,
    after_remove: Callable[[], tuple[list[str], str | None]] | None = None,
    config: dict[str, Any] | None = None,
    cache_dir: Path | str | None = None,
) -> TwoCommitArchiveResult:
    """Shared archive mechanics (issue athenaeum#1625, athenaeum#3618): every page is
    first copied into the shared undo area (:func:`athenaeum.storage.put_undo`; a copy
    that cannot be written aborts before anything is touched), then, on a git store,
    Commit A snapshots *rel_paths*' current on-disk content and Commit B removes them.
    A store with no repository (a synced folder, a plain directory) skips both commits
    and just removes the pages once their undo copies exist. A no-op when *rel_paths*
    is empty.

    *config* is the store configuration the undo copy is read through
    (``load_config`` when ``None``); *cache_dir* is the cache directory the undo area lives
    under (the default cache directory when ``None``). ``committed`` on the result means the archive
    completed: a commit was made on a git store, the pages were removed elsewhere.

    Factored out of :func:`apply_sweep`'s kill-list archive (issue
    athenaeum#1625) so ``athenaeum retire-pages``
    (:mod:`athenaeum.retire_pages`) reuses the EXACT same two-commit
    convention instead of re-implementing it — see the module docstring's
    "Archive (git-rm), not tombstone" note for why this is the one archive
    mechanism in the codebase. :func:`apply_sweep` below calls this
    unchanged in behavior from before this factoring.

    *before_remove*, when given, is called with the recovering commit's SHA
    AFTER Commit A (or its legitimate no-op) and BEFORE the removal — it may
    return an error message to ABORT before any removal (used by
    :func:`apply_sweep` to write the sweep ledger fail-closed, issue
    athenaeum#969 AC1, before Commit B ever runs).

    *after_remove*, when given, is called AFTER ``git rm`` stages the
    removal and BEFORE Commit B — it may perform additional on-disk
    mutations (and its own ``git add``), returning the extra relative
    paths it changed (folded into Commit B's pathspec alongside
    *rel_paths*, so the whole operation still lands in exactly one commit)
    or an error message to abort before Commit B ever runs.
    """
    result = TwoCommitArchiveResult()
    if not rel_paths:
        return result
    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    knowledge_path = storage.legacy_path(res, "knowledge_root")

    # The undo copy first, on every medium (athenaeum#3618): nothing is snapshotted,
    # ledgered or removed until every page has a copy in the shared undo area, and a
    # copy that cannot be written leaves every page where it is.
    undo_error = _put_undo_copies(res.store, rel_paths, config, cache_dir)
    if undo_error is not None:
        log.error("archive: %s", undo_error)
        result.errors.append(undo_error)
        return result

    # A git store keeps its own history as well (the medium's backup); it is no longer
    # the gate. A store with no repository has no snapshot and no recovering commit.
    repo = _repository_at(knowledge_path)
    recovering_sha = ""
    if repo is not None:
        try:
            repo.commit_paths(rel_paths, snapshot_message)
        except (HistoryError, AccessDenied) as exc:
            msg = f"provenance-snapshot commit failed: {exc}"
            log.error("archive: %s", msg)
            result.errors.append(msg)
            return result

        try:
            head_sha = repo.head()
            head_error = "the repository has no commit"
        except (HistoryError, AccessDenied) as exc:
            head_sha, head_error = None, str(exc)
        if head_sha is None:
            msg = f"could not resolve recovering commit SHA: {head_error}"
            log.error("archive: %s", msg)
            result.errors.append(msg)
            return result
        recovering_sha = head_sha
    result.recovering_commit = recovering_sha or None

    if before_remove is not None:
        err = before_remove(recovering_sha)
        if err is not None:
            result.errors.append(err)
            return result

    # A page git never tracked (a held raw file, athenaeum#3178) has nothing to record
    # once deleted; naming it in Commit B would make ``git add`` fail. Found BEFORE the
    # delete, because the hold skips a path whose file is gone.
    untracked: set[str] = set()
    if repo is not None:
        try:
            untracked = {p for code, p in repo.status(rel_paths) if code == "??"}
        except (HistoryError, AccessDenied) as exc:
            msg = f"archive: could not read the tracked state of the pages: {exc}"
            log.error("archive: %s", msg)
            result.errors.append(msg)
            return result

    # The pages go first; the hook rebuilds files from the state after the removal, and
    # on a git store its changes join the removal's one scoped commit. A page the
    # snapshot does not hold (a held raw file) is still removed: the undo copy above
    # holds it, so history is not what makes the removal safe.
    removed = 0
    view = dir_view(knowledge_path)
    try:
        for rel in rel_paths:
            view.files.delete(rel)
            removed += 1
    except (OSError, BackendKeyError) as exc:
        msg = (
            f"archive removal failed after {removed} of {len(rel_paths)} page(s): {exc} "
            "(the undo area holds every page)"
        )
        log.error("archive: %s", msg)
        result.errors.append(msg)
        return result

    commit_paths = [p for p in rel_paths if p not in untracked]
    if after_remove is not None:
        extra_paths, err = after_remove()
        if err is not None:
            result.errors.append(err)
            return result
        commit_paths.extend(extra_paths)

    if repo is None:
        # No repository, no commit: the archive is complete once the pages are gone.
        result.committed = True
        return result

    try:
        made = repo.commit_paths(commit_paths, archive_message)
    except (HistoryError, AccessDenied) as exc:
        msg = f"archive commit failed: {exc}"
        log.error("archive: %s", msg)
        result.errors.append(msg)
        return result
    result.committed = made is not None
    return result


def _apply_off_corpus_routing(
    store: storage.StoreArg | None,
    report: SweepReport,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
    config: dict[str, Any] | None = None,
) -> None:
    """Move each ``report.routed_off_corpus`` candidate off-corpus, then
    ``git rm`` the ordinary-corpus copy (issue athenaeum#1116 AC3) — the
    placement half of §8.8's "once a pack exists, it is authoritative".
    Mutates *report*.

    Deliberately a SEPARATE code path from :func:`apply_sweep`'s kill-list
    ``git rm`` below, not a shared refactor of it — this issue is a wiring
    slice; the existing, already-tested archive flow (issues athenaeum#904 and
    athenaeum#969) is left untouched. Mirrors its Commit A (provenance snapshot) / ledger /
    Commit B discipline exactly, so a routed page is exactly as recoverable
    from git history as an archived one, and never removed from the
    ordinary corpus without BOTH a successful off-corpus write and a
    durable ledger record first.
    """
    if not report.routed_off_corpus:
        return

    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    knowledge_path = storage.legacy_path(res, "knowledge_root")
    if not storage.off_corpus_configured(config, knowledge_path):
        # Config changed between build_sweep_report and apply_sweep (or a
        # caller built the report by hand) — refuse rather than doing
        # anything destructive with nowhere to route to (athenaeum#3526: the
        # refusal is the rule; the page stays in the corpus, reported).
        msg = "off-corpus surface not configured at apply time - not routing"
        log.error("decay-sweep: %s", msg)
        report.errors.append(msg)
        return

    repo = _repository_at(knowledge_path)
    if repo is None:
        msg = (
            f"no .git in {knowledge_path} - refusing to sweep (archival is "
            "git-only for recoverability, issue athenaeum#904 AC7)"
        )
        log.warning("decay-sweep: %s", msg)
        report.errors.append(msg)
        return

    kr = local.probe(knowledge_path).resolved
    pairs: list[tuple[SweepCandidate, str]] = []
    for cand in report.routed_off_corpus:
        try:
            rel = str(local.probe(cand.path).resolved.relative_to(kr))
        except ValueError:
            report.errors.append(f"{cand.path.name}: outside knowledge_root - not routed")
            continue
        pairs.append((cand, rel))
    if not pairs:
        return
    rel_paths = [rel for _, rel in pairs]

    # Commit A — provenance snapshot BEFORE any removal, same convention as
    # the kill-list flow below.
    try:
        repo.commit_paths(
            rel_paths,
            f"chore(decay-sweep): provenance snapshot before routing "
            f"{len(rel_paths)} page(s) off-corpus (athenaeum#1116)",
        )
    except HistoryError as exc:
        msg = f"provenance-snapshot commit failed: {exc}"
        log.error("decay-sweep: %s", msg)
        report.errors.append(msg)
        return

    try:
        recovering_sha = repo.head()
        head_error = "the repository has no commit"
    except HistoryError as exc:
        recovering_sha, head_error = None, str(exc)
    if recovering_sha is None:
        msg = f"could not resolve recovering commit SHA: {head_error}"
        log.error("decay-sweep: %s", msg)
        report.errors.append(msg)
        return

    # Off-corpus write BEFORE removal from the ordinary corpus — never a
    # window where the content exists in neither place.
    contents: dict[str, bytes] = {}
    for cand, rel in pairs:
        try:
            data = read_file(cand.path)
            if data is None:
                raise FileNotFoundError(f"no such file: {cand.path}")
            contents[rel] = data
        except (OSError, local.LocalRefusal, BackendKeyError) as exc:
            msg = f"{rel}: unreadable, not routed ({exc})"
            log.error("decay-sweep: %s", msg)
            report.errors.append(msg)
    pairs = [(cand, rel) for cand, rel in pairs if rel in contents]
    if not pairs:
        return
    rel_paths = [rel for _, rel in pairs]
    for rel in rel_paths:
        storage.route_erasure_class_write(
            config, knowledge_path, rel, contents[rel], subject=f"erasure-class page {rel}"
        )

    # Ledger write BEFORE removal from the ordinary corpus (same fail-closed
    # ordering as the kill-list flow's issue athenaeum#969 AC1 discipline).
    swept_at = now_iso()
    ledger_records = [
        SweepLedgerRecord(
            page=rel,
            bucket=cand.bucket,
            valid_until=cand.valid_until,
            swept_at=swept_at,
            recovering_commit=recovering_sha,
        )
        for cand, rel in pairs
    ]
    try:
        write_sweep_ledger(ledger_records, store=res.store)
    except Exception as exc:  # noqa: BLE001 — must abort routing, never proceed past it
        msg = (
            f"sweep-ledger write failed ({type(exc).__name__}): {exc} - "
            "refusing to remove from the ordinary corpus (athenaeum#1116)"
        )
        log.error("decay-sweep: %s", msg)
        report.errors.append(msg)
        return

    try:
        repo.remove_paths(
            rel_paths,
            f"chore(decay-sweep): route {len(rel_paths)} page(s) off-corpus "
            f"(pack-authoritative, athenaeum#1116)",
        )
    except HistoryError as exc:
        msg = f"off-corpus routing removal failed: {exc}"
        log.error("decay-sweep: %s", msg)
        report.errors.append(msg)
        return
    report.applied = True
    report.committed = True
    log.info(
        "decay-sweep: routed %d page(s) off-corpus (pack-authoritative, "
        "athenaeum#1116); committed",
        len(rel_paths),
    )


def apply_sweep(
    store: storage.StoreArg | None,
    report: SweepReport,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
    config: dict[str, Any] | None = None,
    cache_dir: Path | str | None = None,
) -> SweepReport:
    """Archive the kill-list (issue athenaeum#904, AC6/AC7; athenaeum#3618).

    Every page is copied into the shared undo area first, on every storage
    medium; a copy that cannot be written leaves the page in place. On a git
    store the removal is also the two-commit shape of
    :func:`athenaeum.pending_merges._apply_fold_into_existing` (Commit A
    provenance snapshot, Commit B removal); a synced folder or a plain
    directory has no commits and its pages are removed once their undo copies
    exist. No medium refuses the sweep. A no-op when the kill-list is empty.
    Mutates and returns *report*.

    Issue athenaeum#969 AC1: between Commit A and Commit B, this function
    writes one durable ledger record per kill-list page
    (:func:`write_sweep_ledger`, into the *store* the sweep was given) and REFUSES to run Commit B —
    the actual removal — when that write fails. On a store with no repository the
    record's ``recovering_commit`` is the empty string (the row format is unchanged).

    Issue athenaeum#1116 AC3: ``report.routed_off_corpus`` (built by
    :func:`build_sweep_report` when the active retention pack is
    authoritative for a page) is applied FIRST, via
    :func:`_apply_off_corpus_routing` — a completely separate code path
    from the kill-list archive below, since a pack-authoritative page is
    never git-rm "archived", it is MOVED off-corpus. *config* threads
    through to that routing only; the kill-list archive below does not
    consult retention packs at all (see :func:`build_sweep_report`).
    """
    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    knowledge_path = storage.legacy_path(res, "knowledge_root")
    _apply_off_corpus_routing(res.store, report, config=config)

    if not report.kill:
        log.info("decay-sweep: kill-list empty - nothing to archive")
        return report

    kr = local.probe(knowledge_path).resolved
    reader = res.store.content_reader()
    pairs: list[tuple[SweepCandidate, str]] = []
    # Issue athenaeum#2217: a swept page's uid must be read from its OWN
    # frontmatter BEFORE it is removed — it is gone afterwards, and
    # `SweepCandidate` carries no uid of its own (only `path`). The same
    # per-page rule `EntityIndex` itself uses, never inferred from a
    # filename.
    uid_by_path: dict[Path, str] = {}
    for cand in report.kill:
        try:
            rel = str(local.probe(cand.path).resolved.relative_to(kr))
        except ValueError:
            report.errors.append(
                f"{cand.path.name}: outside knowledge_root - not swept"
            )
            continue
        pairs.append((cand, rel))
        parsed = EntityIndex.read_page_record(cand.path, reader=reader)
        if parsed is not None:
            uid = str(parsed[0].uid or "").strip()
            if uid:
                uid_by_path[cand.path] = uid
    if not pairs:
        return report
    rel_paths = [rel for _, rel in pairs]

    def _write_ledger_before_remove(recovering_sha: str) -> str | None:
        # Ledger write BEFORE archival (issue athenaeum#969 AC1, fail-closed
        # ordering): a ledger-write failure aborts HERE, before `git rm` ever
        # runs, so a page can never be archived without a durable record of
        # why. Deliberately not try/except-and-continue past this — see
        # `write_sweep_ledger`'s docstring.
        swept_at = now_iso()
        ledger_records = [
            SweepLedgerRecord(
                page=rel,
                bucket=cand.bucket,
                valid_until=cand.valid_until,
                swept_at=swept_at,
                recovering_commit=recovering_sha,
            )
            for cand, rel in pairs
        ]
        try:
            write_sweep_ledger(ledger_records, store=res.store)
        except Exception as exc:  # noqa: BLE001 — must abort archival, never proceed past it
            msg = (
                f"sweep-ledger write failed ({type(exc).__name__}): {exc} - "
                "refusing to archive (issue athenaeum#969 AC1)"
            )
            log.error("decay-sweep: %s", msg)
            return msg
        return None

    archive_result = archive_via_two_commit_git_rm(
        res.store,
        rel_paths,
        snapshot_message=(
            f"chore(decay-sweep): provenance snapshot before archiving "
            f"{len(rel_paths)} expired daily-bucket page(s) (athenaeum#904)"
        ),
        archive_message=(
            f"chore(decay-sweep): archive {len(rel_paths)} expired "
            f"daily-bucket page(s) (athenaeum#904)"
        ),
        before_remove=_write_ledger_before_remove,
        config=config,
        cache_dir=cache_dir,
    )
    report.errors.extend(archive_result.errors)
    if archive_result.committed:
        report.applied = True
        report.committed = True
        log.info(
            "decay-sweep: git-archived %d expired daily-bucket page(s); committed",
            len(rel_paths),
        )
        # Issue athenaeum#2217: settle each swept page's contact record now
        # that it is actually gone, using the uid captured before removal
        # above. A decay-sweep removal records no merge target, so there is
        # never a successor.
        for cand, _rel in pairs:
            swept_uid = uid_by_path.get(cand.path)
            if swept_uid:
                settle_removed_uid_records_after_removal(
                    knowledge_path,
                    swept_uid,
                    successor_uid=None,
                    reason=REASON_PAGE_REMOVED,
                    config=config,
                )
    return report
