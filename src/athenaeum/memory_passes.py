# SPDX-License-Identifier: Apache-2.0
"""The passes a run makes over the auto-memory files (athenaeum#3351).

* the stamps each file gets first: its claim kind and its decay bucket;
* the owner-note bridge and the transcript receipts;
* the cluster pass, whole or limited to what changed, and the merge that follows it;
* the retire pass, and the pass that resolves open questions again.

The run loop (:mod:`athenaeum.librarian`) decides when each one runs, and hands in its run
context where a pass needs it. The context is typed ``Any`` here because this module never
imports ``librarian``.

Layering: tier 6 routines.
"""

from __future__ import annotations

import contextlib
import logging
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from athenaeum import storage as _storage
from athenaeum.clusters import (
    cluster_auto_memory_files,
    prune_cluster_rotations,
    resolve_cluster_output_path,
    resolve_cluster_threshold,
    resolve_rotation_retention,
    write_cluster_report,
)
from athenaeum.compile_io import path_exists, run_knowledge_store, run_subdir, run_wiki
from athenaeum.config import resolve_extra_intake_roots
from athenaeum.config_core import resolve_cache_dir as _resolve_cache_dir_config
from athenaeum.delta import _relpath_for, compute_affected_clusters, splice_cluster_report
from athenaeum.intake import memory_is_picked
from athenaeum.merge import (
    _SOURCES_RE,
    AUTO_WIKI_PREFIX,
    _is_filled,
    _page_sections,
    _split_at_stand_ins,
    derive_topic_slug,
    merge_clusters_to_wiki,
    read_cluster_rows,
    resolve_member_path,
    synthesize_body,
)
from athenaeum.models import AutoMemoryFile, TokenUsage, parse_frontmatter
from athenaeum.owner_memory_bridge import bridge_owner_memories
from athenaeum.owner_settings import resolve_owner_bridge_memory_types
from athenaeum.person_hints import owner_uid_from_config
from athenaeum.person_registry import PersonRegistry
from athenaeum.provider import LLMBackend
from athenaeum.recall_settings import resolve_person_registry_root
from athenaeum.run_settings import (
    resolve_delta_max_affected_clusters,
    resolve_delta_max_affected_members,
)
from athenaeum.storage import load_config, load_entity_index, resolve_locator_surfaces, root_arg
from athenaeum.storage import local as _storage_local
from athenaeum.stricter_note import label_rule, note_fits_unlabelled
from athenaeum.transcript_verify import default_projects_root

log = logging.getLogger(__name__)


def _without_stricter(
    clusters: list,
    auto_memory_files: list[AutoMemoryFile],
    config: dict[str, object] | None,
    indexed_roots: list[Path],
) -> list:
    """*clusters* as the report keeps them: the report is committed, and a file name can say
    what a note is about, so a memory stricter than a compiled page takes is only counted
    (athenaeum#4490)."""
    rule = label_rule(config)
    if rule is None:
        return clusters
    private = {
        _relpath_for(am.path, indexed_roots)  # as the report names a member
        for am in auto_memory_files
        if not note_fits_unlabelled(am.path, rule)
    }
    kept: list = []
    for cluster in clusters:
        members = [m for m in cluster.member_paths if m not in private]
        left_out = len(cluster.member_paths) - len(members)
        if not left_out:
            kept.append(cluster)
        elif members:
            # The rationale quotes words the members share, so it goes too.
            kept.append(
                replace(
                    cluster,
                    member_paths=members,
                    rationale="stricter members left out",
                    stricter_members=cluster.stricter_members + left_out,
                )
            )
    if private:
        log.info(
            "cluster pass: %d memory file(s) have a label stricter than a compiled page "
            "takes (privacy.labels); the cluster report does not name them",
            len(private),
        )
    return kept


def _write_cluster_report_and_prune(
    clusters: list,
    output_path: Path,
    store: _storage.StorageFacade,
    resolved_config: dict[str, object] | None,
) -> None:
    """Write *clusters* to the canonical report and prune old rotations (athenaeum#311)."""
    knowledge_root = root_arg(store, "knowledge_root")
    from athenaeum.store_decisions import open_store_scope

    # The report write and the rotation prune are gated by the open store (athenaeum#3863).
    with open_store_scope(knowledge_root, resolved_config):
        canonical, timestamped = write_cluster_report(clusters, output_path)
        log.info(
            "cluster report written: %s (rotated copy: %s)",
            canonical,
            timestamped,
        )
        if timestamped is not None:
            retention = resolve_rotation_retention(
                store, config=resolved_config
            )
            try:
                pruned = prune_cluster_rotations(output_path, keep=retention)
                if pruned:
                    log.info(
                        "pruned %d old cluster rotation(s) (retention=%d)",
                        len(pruned),
                        retention,
                    )
            except Exception as exc:  # noqa: BLE001 — rotation prune is non-fatal
                log.warning("cluster rotation prune failed (non-fatal): %s", exc)


def _picked_members(
    rows: list[dict[str, Any]], indexed_roots: list[Path], config: dict[str, object] | None
) -> set[Path]:
    """The members of the report's *rows* that a privacy rule picks: in a report from before
    the rule, for discovery offers none (athenaeum#4486)."""
    if not _storage.label_rules(config) and not _storage.whole_page_types(config):
        return set()
    found: set[Path] = set()
    for ref in {str(member) for row in rows for member in row.get("member_paths", ())}:
        path = resolve_member_path(ref, indexed_roots)
        try:
            data = None if path is None else _storage.read_file(path)
        except (OSError, _storage_local.LocalRefusal, _storage.BackendKeyError):
            continue
        if path is None or data is None:
            continue
        text = data.decode("utf-8", "replace")
        if memory_is_picked(config, path.name, parse_frontmatter(text)[0], text):
            found.add(path)
    return found


def _member_exists(ref: str, indexed_roots: list[Path]) -> bool:
    """Whether the memory file *ref* of the report is there. One that cannot be read is."""
    path = resolve_member_path(ref, indexed_roots)
    try:
        return path is not None and _storage.read_file(path) is not None
    except (OSError, _storage_local.LocalRefusal, _storage.BackendKeyError):
        return True


def forget_picked_memories(
    store: _storage.StorageFacade, config: dict[str, object] | None
) -> None:
    """Take the clusters with a memory file a privacy rule picks out of the report, which is
    committed and names its members. For a run that has no other memory file: any other run
    makes those clusters again without the file (athenaeum#4486)."""
    root = root_arg(store, "knowledge_root")
    config = config if config is not None else load_config(root)
    roots = resolve_extra_intake_roots(root, config=config)
    output_path = resolve_cluster_output_path(store, config=config)
    ruled = (
        _storage.label_rules(config) or _storage.whole_page_types(config) or label_rule(config)
    )
    rows = read_cluster_rows(output_path) if ruled else []
    changed = False
    kept: list[dict[str, Any]] = []
    for row in rows:
        if _picked_members([row], roots, config):
            changed = True
            continue
        members = [str(member) for member in row.get("member_paths", ())]
        # athenaeum#4490: the name of a file that is gone stays out.
        there = [m for m in members if _member_exists(m, roots)]
        changed |= there != members
        if there:
            kept.append({**row, "member_paths": there})
    if changed:
        _write_cluster_report_and_prune(
            splice_cluster_report(kept, set(), []), output_path, store, config
        )


@dataclass
class PickedPages:
    """The memory pages in ``wiki/`` with text of a file a page rule picks (``listed``), and
    those of which nobody can tell (``unknown``), as paths below the knowledge folder."""

    listed: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _MemoryText:
    """One text of a memory file: as it is in ``raw/``, or a copy kept for undo."""

    name: str  # the name a page keeps as an alias
    paragraphs: frozenset[str]  # as a page's section has them
    sources: frozenset[tuple[str, str]]  # (session, turn) as a page cites them
    picked: bool


def _source_key(entry: Any) -> tuple[str, str]:
    if not isinstance(entry, dict):
        return str(entry), ""
    turn = entry.get("turn")
    return str(entry.get("session", "")), "" if turn is None else str(turn)


def _memory_text(ref: str, data: bytes, rules: Any) -> _MemoryText:
    scope, _, filename = ref.partition("/")
    text = data.decode("utf-8", "replace")
    meta, body = parse_frontmatter(text)
    meta = meta if isinstance(meta, dict) else {}
    said = _page_sections(synthesize_body([(scope, filename, body)]))
    cited = meta.get("sources")
    if not (isinstance(cited, list) and cited):
        cited = [{"session": meta.get("originSessionId"), "turn": meta.get("originTurn")}]
    return _MemoryText(
        name=str(meta.get("name") or Path(filename).stem).strip(),
        paragraphs=frozenset(p for paragraphs in said.values() for p in paragraphs),
        sources=frozenset(_source_key(c) for c in cited),
        picked=bool(_storage.raw_file_rules(rules, filename, text)),
    )


def _says(paragraphs: list[str], text: _MemoryText) -> bool:
    """Whether every paragraph of a page's section is in *text*. One that a privacy rule took
    a value out of is, when a paragraph of *text* is the same with a value in that place."""
    for paragraph in paragraphs:
        if paragraph in text.paragraphs:
            continue
        pieces = _split_at_stand_ins(paragraph)
        if len(pieces) < 2 or not any(_is_filled(pieces, own) for own in text.paragraphs):
            return False
    return True


def memory_pages_with_picked_files(
    store: _storage.StorageFacade, config: dict[str, Any] | None
) -> PickedPages:
    """The ``wiki/auto-*.md`` pages with a file a page rule picks among their sources
    (athenaeum#4524), such as those compiled before the rule. Writes nothing, and reads no
    file without a page rule.

    A page names its sources in its ``## From`` headings. A source is judged by the file in
    ``raw/`` and by the copies kept for undo: picked when any of them is. It is not picked
    only when one of them also says all the page has from it. Otherwise, as for a file that
    is gone or was changed, nobody can tell."""
    rules = _storage.label_rules(config)
    found = PickedPages()
    if not rules:
        return found
    knowledge_root = root_arg(store, "knowledge_root")
    pages = _storage.dir_view(knowledge_root / "wiki").files
    names = [
        each.key.name
        for each in pages.list("", recursive=False, pattern=f"{AUTO_WIKI_PREFIX}*.md")
    ]
    if not names:
        return found

    files: dict[str, list[_MemoryText]] = {}  # by "<scope>/<file>"
    unread: set[str] = set()
    copies: dict[str, list[_MemoryText]] = {}
    for root in resolve_extra_intake_roots(knowledge_root, config=config):
        view = _storage.dir_view(root, external_roots=[default_projects_root()])
        for scope in view.files.dirs() if view.present() else ():
            for each in view.files.list(f"{scope}/", recursive=False, pattern="*.md"):
                ref = f"{scope}/{each.key.name.rpartition('/')[2]}"
                try:
                    data = view.files.read(each.key.name)
                except (OSError, _storage_local.LocalRefusal, _storage.BackendKeyError):
                    data = None
                if data is None:
                    unread.add(ref)
                else:
                    files.setdefault(ref, []).append(_memory_text(ref, data, rules))
        for path, _when, data in _storage.undo_copies_below(root):
            ref = f"{path.parent.name}/{path.name}"
            copies.setdefault(ref, []).append(_memory_text(ref, data, rules))

    for name in sorted(names):
        shown = f"wiki/{name}"
        try:
            data = pages.read(name)
            text = None if data is None else data.decode("utf-8")
        except (
            OSError,
            UnicodeDecodeError,
            _storage_local.LocalRefusal,
            _storage.BackendKeyError,
        ):
            found.unknown.append(shown)
            continue
        if text is None:
            continue
        said, body = parse_frontmatter(text)
        meta: dict[str, Any] = said if isinstance(said, dict) else {}
        # Behind the last section come the sources; a claim there can be many lines long.
        ends = [match.start() for match in _SOURCES_RE.finditer(body)]
        sections = _page_sections(body[: ends[-1]] if ends else body)
        if meta and meta.get("type") != "auto-memory" and not sections:
            continue
        picked = unknown = False
        explained = {str(meta.get("name", ""))}  # the names the page's aliases may be
        for header, paragraphs in sections.items():
            ref = header.split("`")[1] if header.count("`") > 1 else ""  # a marker may follow
            filename = ref.rpartition("/")[2]
            kept = [*files.get(ref, ()), *copies.get(ref, ())]
            explained.update([Path(filename).stem, *(each.name for each in kept)])
            # The name alone can say the kind of a file that is gone.
            if any(each.picked for each in kept) or _storage.raw_file_rules(rules, filename, ""):
                picked = True
            elif ref in unread or not any(_says(paragraphs, each) for each in kept):
                unknown = True
        # A file whose paragraphs an earlier one has too gets no heading of its own.
        scopes = {str(s) for s in meta.get("origin_scopes") or ()}
        aliases = {str(a) for a in meta.get("aliases") or ()}
        cited = {_source_key(s) for s in meta.get("sources") or ()}
        on_page = {p for paragraphs in sections.values() for p in paragraphs}
        for ref, texts in files.items():
            if ref.partition("/")[0] not in scopes:
                continue
            explained.update(each.name for each in texts)
            picked |= any(
                each.picked
                and (each.name in aliases or each.name == meta.get("name") or each.sources & cited)
                and each.paragraphs <= on_page
                for each in texts
            )
        # No heading at all, or a name of a file that is nowhere: what was there is not known.
        unknown |= bool(aliases - explained) or (not sections and bool(meta or body.strip()))
        if picked:
            found.listed.append(shown)
        elif unknown:
            found.unknown.append(shown)
    return found


def _run_cluster_pass(
    auto_memory_files: list[AutoMemoryFile],
    store: _storage.StorageFacade,
    *,
    config: dict[str, object] | None = None,
    dry_run: bool = False,
    changed_paths: set[Path] | None = None,
    out_embedder_counts: dict[str, int] | None = None,
) -> set[str] | None:
    """Cluster discovered auto-memory files and write the JSONL report.

    Reuses the recall-index chromadb collection via
    :class:`athenaeum.search.VectorBackend`; falls back to a hashing-
    trick vector if the index is unavailable.

    ``out_embedder_counts`` (issue athenaeum#1279) is threaded straight through to
    every :func:`athenaeum.clusters.cluster_auto_memory_files` call this
    function makes (whole-corpus and, via :func:`_delta_cluster_pass`, the
    delta pool) — see that function's own ``out_embedder_counts`` docstring.
    ``None`` (the default) skips it entirely.

    Returns:
        - ``None`` in the whole-corpus mode (the merge pass should recompile
          every cluster), including the dry-run, empty-input, and
          no-extra-roots short circuits, AND every delta fallback (D1-D3/D2).
        - ``set[str]`` when the delta path (issue athenaeum#370 PR2) engaged: the NEW
          cluster ids that were (re)clustered and written this pass, so the
          merge pass can recompile ONLY those and leave every unaffected
          ``wiki/auto-*.md`` untouched.

    ``changed_paths`` (issue athenaeum#370 PR2) is the set of absolute auto-memory paths
    that changed this run. When provided AND delta is viable, only those files
    and their affected clusters are re-clustered + spliced into the existing
    report. ``None`` (the default) preserves the whole-corpus behaviour
    byte-for-byte.
    """
    knowledge_root = root_arg(store, "knowledge_root")
    if not auto_memory_files:
        return None

    resolved_config = config if config is not None else load_config(knowledge_root)
    indexed_roots = resolve_extra_intake_roots(knowledge_root, config=resolved_config)
    if not indexed_roots:
        log.info("cluster pass: no extra intake roots configured — skipping")
        return None

    threshold = resolve_cluster_threshold(
        store, config=resolved_config
    )

    # Issue athenaeum#370: a dry-run must not cluster at all — ``cluster_auto_memory_files``
    # opens the chromadb collection (loading ONNX) to fetch embeddings. Return
    # BEFORE that call so a dry-run stays a cheap preview even if some other
    # caller reaches this pass under dry_run (defense-in-depth: ``run()`` also
    # guards the call site, and ``ingest(dry_run=True)`` no longer invokes run).
    if dry_run:
        log.info(
            "  [DRY RUN] cluster pass: %d auto-memory file(s) — skipping "
            "clustering (no chromadb/model load)",
            len(auto_memory_files),
        )
        return None

    cache_dir = _resolve_cache_dir_config()
    output_path = resolve_cluster_output_path(
        store, config=resolved_config
    )

    # Issue athenaeum#370 PR2: delta-scoped cluster pass. Only reachable when a caller
    # threads ``changed_paths`` (ingest / session_end); the nightly ``run``
    # never does, so it always takes the whole-corpus path below. An EMPTY set
    # is a valid delta ("no auto-memory changed this run") — distinct from
    # ``None`` (whole-corpus) — and resolves to a no-op merge that rewrites
    # nothing, so an entity-only ingest never churns the auto-memory wiki.
    if changed_paths is not None:
        affected_ids = _delta_cluster_pass(
            auto_memory_files,
            changed_paths,
            output_path,
            indexed_roots=indexed_roots,
            cache_dir=cache_dir,
            threshold=threshold,
            store=store,
            resolved_config=resolved_config,
            out_embedder_counts=out_embedder_counts,
        )
        if affected_ids is not None:
            return affected_ids
        # else: a fallback trigger fired (already logged) — fall through to the
        # whole-corpus compile below, which is always correct.

    clusters = cluster_auto_memory_files(
        auto_memory_files,
        indexed_roots=indexed_roots,
        cache_dir=cache_dir,
        threshold=threshold,
        out_embedder_counts=out_embedder_counts,
    )

    log.info(
        "cluster pass: %d auto-memory file(s) → %d cluster(s) at cos>=%.2f",
        len(auto_memory_files),
        len(clusters),
        threshold,
    )

    _write_cluster_report_and_prune(
        _without_stricter(clusters, auto_memory_files, resolved_config, indexed_roots),
        output_path,
        store,
        resolved_config,
    )
    return None


def _delta_cluster_pass(
    auto_memory_files: list[AutoMemoryFile],
    changed_paths: set[Path],
    output_path: Path,
    *,
    indexed_roots: list[Path],
    cache_dir: Path,
    threshold: float,
    store: _storage.StorageFacade | None = None,
    resolved_config: dict[str, object] | None,
    out_embedder_counts: dict[str, int] | None = None,
) -> set[str] | None:
    """Delta-scoped cluster pass (issue athenaeum#370 PR2). ``None`` = fall back to full.

    Reads the prior cluster report, computes the affected scope, re-clusters
    only the affected pool, splices the result back into the report, and returns
    the NEW cluster ids for the merge pass to recompile. Any fallback trigger
    (D1-D3/D2) returns ``None`` after logging its reason.
    """
    if store is None:
        raise TypeError("a store is required (athenaeum#3940)")
    prior_rows = read_cluster_rows(output_path)
    # As if they had been removed: their clusters, and the pages, are made again without them.
    changed_paths = changed_paths | _picked_members(prior_rows, indexed_roots, resolved_config)
    scope = compute_affected_clusters(
        changed_paths,
        prior_rows,
        auto_memory_files,
        indexed_roots=indexed_roots,
        cache_dir=cache_dir,
        threshold=threshold,
        max_affected_clusters=resolve_delta_max_affected_clusters(resolved_config),
        max_affected_members=resolve_delta_max_affected_members(resolved_config),
    )
    if scope is None:
        return None

    new_partial = cluster_auto_memory_files(
        scope.pool,
        indexed_roots=indexed_roots,
        cache_dir=cache_dir,
        threshold=threshold,
        out_embedder_counts=out_embedder_counts,
    )
    # athenaeum#4490: what follows sees what the report holds.
    new_partial = _without_stricter(
        new_partial, auto_memory_files, resolved_config, indexed_roots
    )
    spliced = splice_cluster_report(prior_rows, scope.affected_ids, new_partial)

    # Issue athenaeum#681: complete-linkage formation splits a re-clustered pool into
    # several cliques, most of which are byte-identical to their prior rows
    # (a change usually re-partitions only one corner of a component). The
    # merge pass rewrites the wiki entry for every cluster id we return here,
    # so returning the WHOLE pool would churn untouched entries (new mtime,
    # identical bytes) — diverging from a full run, which only rewrites what
    # actually changed. Return exactly the cliques that are genuinely new /
    # re-partitioned (a content-addressed id absent from the prior report) OR
    # whose membership is unchanged but contains a file whose body changed
    # (same path-derived id, new content). Everything else is left untouched.
    prior_ids = {str(row.get("cluster_id", "")) for row in prior_rows}
    changed_relpaths = {_relpath_for(p, indexed_roots) for p in changed_paths}
    recompile_ids = {
        c.cluster_id
        for c in new_partial
        if c.cluster_id not in prior_ids
        or any(mp in changed_relpaths for mp in c.member_paths)
    }

    log.info(
        "delta cluster pass: %d changed file(s), %d pooled member(s) → "
        "%d affected cluster(s) re-clustered, %d changed clique(s) to recompile; "
        "%d total cluster(s) in report",
        len(changed_paths),
        len(scope.pool),
        len(new_partial),
        len(recompile_ids),
        len(spliced),
    )
    _write_cluster_report_and_prune(
        _without_stricter(spliced, auto_memory_files, resolved_config, indexed_roots),
        output_path,
        store,
        resolved_config,
    )
    return recompile_ids


def _delta_slug_collision(
    store: _storage.StorageFacade,
    config: dict[str, object] | None,
    affected_ids: set[str],
) -> bool:
    """F6 guard: does any affected cluster's slug collide run-globally?

    A full merge resolves topic-slug collisions run-globally — the first row (in
    report order) with a given base slug keeps it, later ones are suffixed. A
    delta merge only writes the affected subset, so if an affected entry's
    derived base slug also belongs to ANOTHER corpus cluster (affected or not),
    a subset merge could assign a different final slug than the whole-corpus
    merge would. Detecting that here lets :func:`athenaeum.librarian.run` fall back
    to a full whole-corpus compile (always correct) rather than risk a divergent slug.
    ``derive_topic_slug`` is pure over ``member_paths`` + ``cluster_id``, so this
    reads the (already spliced) report and needs no re-clustering.
    """
    output_path = resolve_cluster_output_path(
        store, config=config
    )
    rows = read_cluster_rows(output_path)
    slug_to_ids: dict[str, set[str]] = {}
    for row in rows:
        cid = str(row.get("cluster_id", ""))
        member_paths = [str(m) for m in row.get("member_paths", [])]
        slug = derive_topic_slug(member_paths, cid)
        slug_to_ids.setdefault(slug, set()).add(cid)
    for ids in slug_to_ids.values():
        if len(ids) > 1 and ids & affected_ids:
            return True
    return False


def compile_auto_memory(
    auto_memory_files: list[AutoMemoryFile],
    store: _storage.StorageFacade,
    *,
    config: dict[str, object] | None,
    dry_run: bool,
    client: Any,
    changed_paths: set[Path] | None,
    deadline: float | None = None,
    full_compile_due: bool = False,
    out_delta_taken: dict[str, bool] | None = None,
    out_merge_stats: dict | None = None,
    out_embedder_counts: dict[str, int] | None = None,
) -> list:
    """Cluster (C2) + merge (C3) the auto-memory corpus. Returns the entries.

    ``client`` decides the delta posture only: a ``None`` client is the
    deterministic path, a live one the live-client delta path (below). Issue
    athenaeum#1256 retired C4, so this pass no longer forwards a per-knob
    client, a token-usage accumulator, an API-call budget or a heartbeat to
    :func:`athenaeum.merge.merge_clusters_to_wiki` — that pass makes no LLM
    call and accepts none of them.

    Issue athenaeum#370 PR2: this is the single choke point for the delta-scoped compile,
    extracted from :func:`athenaeum.librarian.run` so the equivalence test can drive the EXACT
    orchestration on the deterministic ``client=None`` path (run's own
    pre-flight refuses a keyless ``api``-provider full pipeline, so the test
    cannot reach this logic through run()).

    Delta cadence contract (issue athenaeum#463, slice D of athenaeum#460, supersedes the
    original athenaeum#370 PR2 D5 fallback): the deterministic ``client is None`` path
    (session_end / ingest tier0, no LLM) is always delta-eligible
    (athenaeum#2461 — the ``librarian.delta.enabled`` off switch was removed).
    The nightly LLM run — a live client — is ALSO always delta-eligible
    (athenaeum#2461 removed ``librarian.delta.live_client`` too), gated only
    by ``not full_compile_due``. ``full_compile_due`` is ``True`` when the
    periodic whole-corpus
    reconciliation cadence (:func:`athenaeum.config.
    resolve_full_compile_every_days`, default every 7 days — see :func:`athenaeum.librarian.run`'s
    ``full_compile_due`` computation) is due, or when the caller forces it
    (``--full-compile`` / ``full_compile=True``). This periodic full compile is
    the corpus-consistency backstop for the live-client delta path: it is the
    ONLY mechanism that re-enters TTL-decayed (athenaeum#251) auto ``not_a_conflict``
    suppressions and reconciles any drift a scoped delta merge could not see
    (the cross-scope contradiction sweep, run-global slug resolution, etc.).
    Issue athenaeum#251 TTL expiry does NOT, by itself, force affected-cluster
    re-detection on an otherwise-eligible delta night — only the scheduled
    full-compile reconciliation does. All existing delta fallbacks (F6 slug
    collision, the D2 affected-cluster/member caps inside
    :func:`_run_cluster_pass`, the empty-delta no-op) are unchanged and still
    apply on the live-client delta path exactly as they do on the deterministic
    path — any uncertainty in the delta closure still falls back to a full
    whole-corpus compile. All new params default to the whole-corpus
    behaviour, so a call with ``changed_paths=None`` (or
    ``full_compile_due=False`` with no live client) is byte-identical to the
    pre-athenaeum#370 pipeline.

    ``out_delta_taken`` (issue athenaeum#463) is an optional mutable out-param
    (mirrors :func:`athenaeum.librarian._raw_hash_snapshot`'s ``out_stats`` convention): when
    given, this function sets ``out_delta_taken["taken"]`` to whether the
    merge that just ran was ACTUALLY delta-scoped (``only_cluster_ids is not
    None`` at the merge call site) rather than whole-corpus. This is the one
    reliable signal for "whole-corpus ran" — it reflects every fallback
    (ineligible gate, D1-D3 inside :func:`_run_cluster_pass`, F6 slug
    collision) uniformly, unlike re-deriving it from the input arguments.
    ``run()`` uses it to decide whether to reset the full-compile cadence
    stamp. ``None`` (the default) skips the out-param write entirely.

    ``out_merge_stats`` (issue athenaeum#464, slice E of athenaeum#460) is threaded straight
    through as :func:`athenaeum.merge.merge_clusters_to_wiki`'s ``out_stats``
    out-param, so the caller gets the detector/resolver call-count breakdown
    (``haiku_calls``, ``resolve_calls``, ``chunks_run``,
    ``pairs_added_via_similarity``, ``entries_merged``,
    ``escalations_written``) without recomputing it. ``None`` (the default)
    skips the out-param write entirely.

    ``out_embedder_counts`` (issue athenaeum#1279) is threaded straight through to
    :func:`_run_cluster_pass` (see its own docstring) — a per-file
    ``{EMBEDDER_*: count}`` tally of this run's cluster-pass embedding
    resolution. On the F6 slug-collision fallback below, the dict is
    CLEARED before the whole-corpus re-run: that re-run supersedes the
    discarded delta attempt's clustering entirely, so counting both would
    double-count the same files. ``None`` (the default) skips it entirely.

    """
    knowledge_root = root_arg(store, "knowledge_root")
    live_delta_enabled = not full_compile_due
    delta_eligible = (
        not dry_run
        and changed_paths is not None
        and (client is None or live_delta_enabled)
    )
    if changed_paths is not None and not delta_eligible and not dry_run:
        if client is not None and full_compile_due:
            log.info(
                "delta: periodic full-compile reconciliation due "
                "(librarian.full_compile_every_days) — whole-corpus compile"
            )

    only_cluster_ids = _run_cluster_pass(
        auto_memory_files,
        store,
        config=config,
        dry_run=dry_run,
        changed_paths=changed_paths if delta_eligible else None,
        out_embedder_counts=out_embedder_counts,
    )

    # F6: run-global slug-collision guard. If any affected entry's slug would
    # collide with another corpus entry, a subset merge could assign a different
    # final slug than the whole-corpus merge — fall back to a full compile, which
    # resolves the collision deterministically.
    if only_cluster_ids is not None and _delta_slug_collision(
        store, config, only_cluster_ids
    ):
        log.warning(
            "delta: affected slug collides run-globally (F6) — re-running "
            "whole-corpus cluster + merge"
        )
        if out_embedder_counts is not None:
            # Issue athenaeum#1279: the discarded delta attempt's tally must not
            # survive into the whole-corpus re-run's total — see this
            # function's own out_embedder_counts docstring above.
            out_embedder_counts.clear()
        _run_cluster_pass(
            auto_memory_files,
            store,
            config=config,
            dry_run=dry_run,
            out_embedder_counts=out_embedder_counts,
        )
        only_cluster_ids = None

    # Issue athenaeum#463: report whether this compile actually took the delta path
    # (reflects every fallback uniformly — see the ``out_delta_taken`` docstring
    # above) BEFORE the merge call, since ``only_cluster_ids`` is fully settled
    # here.
    if out_delta_taken is not None:
        out_delta_taken["taken"] = only_cluster_ids is not None

    # C3: merge clusters into canonical wiki/auto-*.md entries. Issue
    # athenaeum#1256 retired C4, so this pass makes no LLM call of its own and
    # takes no client, usage, call-budget or heartbeat argument any more.
    # When ``only_cluster_ids`` is set (delta path), only the affected entries
    # are merged + written; every unaffected wiki page is left untouched.
    from athenaeum.store_decisions import open_store_scope

    # The merged pages are gated by the open store (athenaeum#3861); a dry run writes
    # nothing, so it opens nothing.
    with contextlib.nullcontext() if dry_run else open_store_scope(knowledge_root, config):
        return merge_clusters_to_wiki(
            store,
            auto_memory_files=auto_memory_files,
            config=config,
            dry_run=dry_run,
            only_cluster_ids=only_cluster_ids,
            deadline=deadline,
            out_stats=out_merge_stats,
        )


def run_retire(
    merged_entries: list,
    store: _storage.StorageFacade,
    *,
    config: dict[str, object] | None,
    dry_run: bool,
    projects_root: Path | None,
    live_session_guard: bool | None = None,
):
    """Run the move-then-retire pass (issue athenaeum#261) over the merged entries.

    Thin wrapper around :func:`athenaeum.retire.run_retire_pass` so the run
    loop stays readable. Lazy-imports ``retire`` to avoid a hard import cycle
    (retire imports merge, not librarian). A retire hiccup must never abort the
    nightly compile — the held raw simply stays in the queue for the next run —
    so the exception is caught, but it is logged at ERROR with the traceback
    (Quine C1) so a persistently-failing retire is visible to monitoring rather
    than buried in a WARNING. Returns the :class:`RetireReport` on success, or
    ``None`` when the pass raised.

    ``live_session_guard`` (issue athenaeum#1728) is the CLI ``--no-live-session-guard``
    / yaml ``librarian.live_session_guard`` override, threaded straight
    through to :func:`~athenaeum.retire.run_retire_pass` -- ``None`` resolves
    there via config (default on).
    """
    knowledge_root = root_arg(store, "knowledge_root")
    from athenaeum.retire import run_retire_pass
    from athenaeum.store_decisions import open_store_scope

    try:
        # The pass's deletes, index sweep and page writes are gated by the open store
        # (athenaeum#3859); its undo copies reuse that store rather than opening a second.
        with open_store_scope(knowledge_root, config):
            # The store this scope opened: facade_for returns the newest live store on
            # the root, so the pass reuses it rather than opening a second
            # (athenaeum#3919).
            return run_retire_pass(
                merged_entries,
                _storage.facade_for(knowledge_root, config),
                config=config,
                dry_run=dry_run,
                projects_root=projects_root,
                live_session_guard=live_session_guard,
            )
    except Exception:
        log.exception(
            "retire pass failed; leaving raw intake in place (nothing retired)"
        )
        return None


def run_reresolve_pass(
    store: _storage.StorageFacade,
    *,
    config: dict[str, object] | None,
    client: LLMBackend | None,
    usage: TokenUsage | None = None,
) -> int:
    """Re-resolve open, proposal-less pending questions (issue athenaeum#188).

    Thin wrapper around :func:`athenaeum.tiers.reresolve_open_questions` so the
    nightly librarian self-heals transient cap-hit / offline escalations on a
    later, budgeted run. No-op (returns 0) when the pending file is absent or
    when ``client`` is ``None`` (offline → leave blocks raw, re-resolvable).
    Failures are swallowed: a re-resolve hiccup must never block the run.
    """
    knowledge_root = root_arg(store, "knowledge_root")
    from athenaeum.tiers import reresolve_open_questions

    pending_path = knowledge_root / "wiki" / "_pending_questions.md"
    if not path_exists(pending_path):
        return 0
    try:
        return reresolve_open_questions(
            pending_path, store=store, client=client, config=config, usage=usage
        )
    except Exception as exc:  # noqa: BLE001 — heal pass must not fail the run
        log.warning("reresolve pass failed (%s); leaving questions untouched", exc)
        return 0


def stamp_unclassified_claim_kinds(
    auto_memory_files: list[AutoMemoryFile],
    client: Any,
    config: dict[str, object] | None,
    usage: TokenUsage | None,
    *,
    store: _storage.StorageFacade | None = None,
    location: str | None = None,
) -> None:
    """Stamp ``claim_kind:`` onto each not-yet-classified auto-memory file (athenaeum#742).

    Wires :func:`athenaeum.claim_kind.stamp_claim_kind` into the nightly
    intake path: the single natural point where the run already holds a live
    ``classify``-knob client (``ctx.classify_client``, issue athenaeum#841 — same
    client the C4 contradiction detector uses, since both serve the
    ``classify`` knob) AND iterates every raw auto-memory file exactly
    once per run. Called from :func:`athenaeum.librarian._run_auto_memory_phase` right after C1
    discovery and BEFORE the C2 cluster pass, so a freshly-stamped
    ``claim_kind`` is visible to clustering, C3 merge, and (via
    :func:`athenaeum.resolutions._stance_attribution_verdict`) the C4
    resolver in the SAME run it was stamped.

    ``stamp_claim_kind`` is itself idempotent and fail-open (see
    ``claim_kind.py``): a file that already carries a valid ``claim_kind:``
    is skipped with NO LLM call (an author-supplied value is never
    overwritten), and a classification failure leaves the file unstamped
    rather than raising. This wrapper additionally short-circuits on
    ``am.claim_kind`` (already populated by :func:`athenaeum.intake.discover_auto_memory_files`
    from the on-disk frontmatter) so an already-classified file costs not
    even a frontmatter re-read.

    On a successful stamp, updates ``am.claim_kind`` on the (mutable)
    in-memory :class:`AutoMemoryFile` record directly — cheaper than
    re-running discovery, and the in-memory record is what clustering/merge/
    resolution consume for the rest of this run.

    No-op when ``client`` is ``None`` (dry-run / keyless run) or the list is
    empty. Never raises: a per-file stamp failure is logged by
    ``stamp_claim_kind`` itself and simply leaves that file unclassified.
    ``getattr(am, "claim_kind"/"path", ...)`` (rather than direct attribute
    access) tolerates the ``SimpleNamespace(origin_scope=...)`` doubles
    several pre-existing budget/deadline tests substitute for
    ``discover_auto_memory_files`` — those tests exercise unrelated run-loop
    machinery and never intended to opt into claim_kind stamping; a bare
    double is treated the same as an already-classified/unpathed record
    (skipped, no call, no crash).
    """
    if client is None or not auto_memory_files:
        return
    # Lazy import (issue athenaeum#742 AC): keeps the claim_kind classifier — and the
    # athenaeum.llm_schemas / pydantic weight it pulls in via observe_claim_kind
    # — off every import path that does not reach this run-loop phase,
    # matching the deferred-import pattern already used for
    # athenaeum.batch.process_batch_run in athenaeum.librarian. In
    # particular this must NEVER be imported at this module's scope, which
    # athenaeum.librarian imports, since librarian is reachable (indirectly) from CLI startup.
    from athenaeum.claim_kind import stamp_claim_kind
    from athenaeum.store_decisions import open_store_scope

    stamped = 0
    with contextlib.ExitStack() as scope:
        # The stamps are gated by the open store of the wiki's parent (athenaeum#3861).
        # With no wiki root there is no store to name and the pass runs as it did.
        if store is not None:
            try:
                # Inside the guard: a value the store-argument seam refuses is
                # reported like a store that cannot be opened (athenaeum#3917).
                wiki_root = root_arg(store, "wiki_root", location=location)
                scope.enter_context(open_store_scope(wiki_root.parent, config))
            except Exception as exc:  # noqa: BLE001 - this pass never raises
                log.warning("claim_kind: the store could not be opened (%s); nothing stamped", exc)
                return
        for am in auto_memory_files:
            if getattr(am, "claim_kind", ""):
                continue
            path = getattr(am, "path", None)
            if path is None:
                continue
            try:
                kind = stamp_claim_kind(path, client, config=config, usage=usage)
            except (_storage.AccessDenied, _storage_local.LocalRefusal) as exc:
                log.warning("claim_kind: the store refused the stamp on %s (%s)", path, exc)
                continue
            if kind:
                am.claim_kind = kind
                stamped += 1
    if stamped:
        log.info(
            "claim_kind: stamped %d previously-unclassified auto-memory file(s)",
            stamped,
        )


def stamp_unbucketed_auto_memory(
    auto_memory_files: list[AutoMemoryFile],
    client: Any,
    config: dict[str, object] | None,
    usage: TokenUsage | None,
    *,
    store: _storage.StorageFacade | None = None,
    location: str | None = None,
) -> None:
    """Stamp ``bucket:`` onto each not-yet-bucketed auto-memory file (athenaeum#1837).

    Structural mirror of :func:`stamp_unclassified_claim_kinds` directly
    above, and deliberately a SECOND pass rather than a widened first one:
    :func:`athenaeum.claim_kind.stamp_claim_kind` short-circuits on a file that
    already carries ``claim_kind:``, and memory files written per the
    operator's conventions already carry it — so folding decay into that
    prompt would skip exactly the files that need buckets. Two prompts, two
    independent idempotence gates.

    Runs from :func:`athenaeum.librarian._run_auto_memory_phase` right AFTER the claim_kind stamp
    and still before the C2 cluster pass, so a freshly-stamped ``bucket`` is
    visible to clustering and the C3 compile in the SAME run it was stamped —
    which is the whole point, since intake already reads ``bucket``
    (``intake.py``'s ``parse_bucket(meta_for_markers)``) and, before this
    function existed, nothing ever wrote it.

    ``stamp_decay_bucket`` is itself idempotent and fail-open (see
    ``decay_bucket.py``): a file that already carries a valid ``bucket:`` is
    skipped with NO LLM call (an author-supplied value is never overwritten),
    and a classification failure leaves the file unstamped rather than raising
    — and never falls back to ``durable``, because the stamp is permanent and
    ``durable`` is already indistinguishable from unset for the sweep. This
    wrapper additionally short-circuits on ``am.bucket`` (already populated by
    :func:`athenaeum.intake.discover_auto_memory_files` from the on-disk frontmatter) so an
    already-bucketed file costs not even a frontmatter re-read.

    On a successful stamp, updates ``am.bucket`` on the (mutable) in-memory
    :class:`AutoMemoryFile` record directly — cheaper than re-running
    discovery, and the in-memory record is what the rest of this run consumes.

    No-op when ``client`` is ``None`` (dry-run / keyless run) or the list is
    empty. Never raises: a per-file stamp failure is logged by
    ``stamp_decay_bucket`` itself and simply leaves that file unbucketed.
    ``getattr(am, "bucket"/"path", ...)`` (rather than direct attribute
    access) tolerates the ``SimpleNamespace(origin_scope=...)`` doubles
    several pre-existing budget/deadline tests substitute for
    ``discover_auto_memory_files`` — those tests exercise unrelated run-loop
    machinery and never intended to opt into bucket stamping; a bare double is
    treated the same as an already-bucketed/unpathed record (skipped, no call,
    no crash).
    """
    if client is None or not auto_memory_files:
        return
    # Lazy import (issue athenaeum#1837 AC): keeps the decay_bucket classifier —
    # and the athenaeum.llm_schemas / pydantic weight it pulls in via
    # observe_decay_bucket — off every import path that does not reach this
    # run-loop phase, exactly as the claim_kind sibling above does. In
    # particular this must NEVER be imported at this module's scope, which
    # athenaeum.librarian imports: librarian is reachable (indirectly) from CLI startup and
    # from the ~3s recall hot path.
    from athenaeum.decay_bucket import stamp_decay_bucket
    from athenaeum.store_decisions import open_store_scope

    stamped = 0
    with contextlib.ExitStack() as scope:
        # The stamps are gated by the open store of the wiki's parent (athenaeum#3861).
        # With no wiki root there is no store to name and the pass runs as it did.
        if store is not None:
            try:
                # Inside the guard: a value the store-argument seam refuses is
                # reported like a store that cannot be opened (athenaeum#3917).
                wiki_root = root_arg(store, "wiki_root", location=location)
                scope.enter_context(open_store_scope(wiki_root.parent, config))
            except Exception as exc:  # noqa: BLE001 - this pass never raises
                log.warning(
                    "decay_bucket: the store could not be opened (%s); nothing stamped", exc
                )
                return
        for am in auto_memory_files:
            if getattr(am, "bucket", ""):
                continue
            path = getattr(am, "path", None)
            if path is None:
                continue
            try:
                bucket = stamp_decay_bucket(path, client, config=config, usage=usage)
            except (_storage.AccessDenied, _storage_local.LocalRefusal) as exc:
                log.warning("decay_bucket: the store refused the stamp on %s (%s)", path, exc)
                continue
            if bucket:
                am.bucket = bucket
                stamped += 1
    if stamped:
        log.info(
            "decay_bucket: stamped %d previously-unbucketed auto-memory file(s)",
            stamped,
        )


def run_owner_memory_bridge(
    ctx: Any, auto_memory_files: list[AutoMemoryFile]
) -> int:
    """Run the athenaeum#2690 owner-note bridge; return notes bridged this run.

    Builds the entity index and person registry only when an owner is
    configured and the type list is non-empty, so a run without an owner pays
    nothing. Never raises: a failure is logged and the run continues.
    """
    if not resolve_owner_bridge_memory_types(ctx.config) or owner_uid_from_config(
        ctx.config
    ) is None:
        return 0
    try:
        # athenaeum#3919: the knowledge root's store, when the run's raw folder is its own.
        if run_subdir(ctx) is not None or Path(ctx.raw_root) != Path(ctx.knowledge_root) / "raw":
            raise ValueError("the raw folder is not <knowledge root>/raw; no store names it")
        raw_store = run_knowledge_store(ctx)
        _bridge_wiki = run_wiki(ctx)
        return bridge_owner_memories(
            auto_memory_files,
            config=ctx.config,
            store=raw_store,
            index=load_entity_index(
                _bridge_wiki.store,
                resolve_locator_surfaces(ctx.knowledge_root, ctx.config),
                reader=ctx.content_reader(),
                location=_bridge_wiki.location,
            ),
            person_registry=PersonRegistry(
                resolve_person_registry_root(ctx.knowledge_root, ctx.config)
            ),
        )
    except Exception as exc:  # noqa: BLE001 — the bridge must not break the run
        log.warning("owner bridge failed (non-fatal): %s", exc)
        return 0


def write_transcript_receipts(
    ctx: Any, auto_memory_files: list[AutoMemoryFile]
) -> None:
    """The athenaeum#753 transcript-receipt writer call, instrumented (athenaeum#2129).

    One-line delegation to
    :func:`athenaeum.transcript_receipts.write_receipts_for_files` (which
    owns the ``librarian.transcript_receipts_enabled`` flag check itself —
    see its docstring for why the check lives there and not here), plus the
    two things athenaeum#2129 adds:

    * ONE ``INFO`` line carrying the writer's counts on every run that
      reaches the writer with the flag ON — **including when every count is
      zero**. The pre-athenaeum#2129 call site logged only a non-zero
      processed count, so the 2026-10-24/25 nightlies that processed nothing
      with the flag on left no record at all, and "the writer found nothing"
      was indistinguishable from "the flag is off".
    * A ``"transcript-receipts"`` :attr:`RunContext.run_profile` entry
      carrying the same counts (plus ``reason``), which flows automatically
      into both :func:`athenaeum.librarian._render_run_summary` and
      :func:`athenaeum.run_summary_log.build_run_summary_ledger_record`
      (``record["phases"]["transcript-receipts"]``), same as every other
      phase's entry — that is the durable readout athenaeum#2048 AC4 asks for.

    Three paths write NOTHING — no log line, no profile entry — leaving the
    run summary byte-identical to a pre-athenaeum#2129 one: ``ctx.dry_run``, no
    caller-held lock, and the flag off (``ReceiptsRunStats.flag_off``). The
    flag-off case is deliberately silent rather than reported as a disabled
    phase: this writer is an opt-in advisor that is off by default, so a
    ``{"reason": "disabled"}`` entry would appear in every default run's
    summary and ledger record.

    Best-effort, like every other observability block in this module: the
    pre-existing non-fatal ``WARNING`` stays, and a raising writer records
    ``reason: failed`` rather than reading as a clean zero.
    """
    if ctx.dry_run or ctx.lock is None:
        return
    _start = time.monotonic()
    try:
        from athenaeum.receipt_sealers import select_sealer
        from athenaeum.receipt_settings import ReceiptSealerConfigError
        from athenaeum.transcript_receipts import write_receipts_for_files

        # issue athenaeum#2039: WHICH sealer is a config decision, resolved
        # here (the one call site) rather than inside the ledger module —
        # `transcript_receipts` owns the seam and deliberately not the
        # selection. The default resolves to `NoopSealer`, so this is
        # behaviour-neutral until `librarian.receipt_sealer` says otherwise,
        # and with `signing` set but no credential reachable the sealer
        # itself degrades to noop with one warning (never a blocked intake).
        #
        # A MISCONFIGURED sealer is the one case that writes no receipt at
        # all this run, and it gets its own reason rather than the generic
        # `failed` below (Seer review on PR athenaeum#2137): without that,
        # a typo in a security knob reads in the run summary exactly like a
        # transient writer error, and the operator has no reason to look at
        # their config. Not raising is deliberate — an advisor phase must
        # never break the run — but it must be unmistakable in the ledger.
        try:
            sealer = select_sealer(ctx.config)
        except ReceiptSealerConfigError as exc:
            log.error(
                "transcript-receipts: librarian.receipt_sealer / "
                "librarian.receipt_signing is invalid, so NO receipts were "
                "written this run: %s",
                exc,
            )
            ctx.run_profile.append(
                (
                    "transcript-receipts",
                    time.monotonic() - _start,
                    {"reason": "sealer-config-invalid"},
                )
            )
            return
        _receipts_res = run_wiki(ctx)
        stats = write_receipts_for_files(
            _receipts_res.store,
            auto_memory_files,
            location=_receipts_res.location,
            config=ctx.config,
            projects_root=ctx.projects_root,
            lock=ctx.lock,
            sealer=sealer,
        )
        if stats.flag_off:
            return
        log.info(
            "transcript receipts: processed %d receipt(s) from %d auto-memory "
            "file(s) (%d with an origin session; skipped %d no_origin, "
            "%d transcript_missing, %d not_classified)",
            stats.receipts_processed,
            stats.files_seen,
            stats.files_with_origin,
            stats.skipped_no_origin,
            stats.skipped_transcript_missing,
            stats.skipped_not_classified,
        )
        _fields: dict[str, Any] = {"reason": "completed", **stats.as_profile_fields()}
    except Exception as exc:  # noqa: BLE001 — advisor must never break a run
        log.warning("transcript-receipts writer failed (non-fatal): %s", exc)
        _fields = {"reason": "failed"}
    ctx.run_profile.append(("transcript-receipts", time.monotonic() - _start, _fields))
