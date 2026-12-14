# SPDX-License-Identifier: Apache-2.0
"""YAML-frontmatter repair utilities.

Two corruption shapes are addressed, both originally introduced by older
versions of cwc-side enricher scripts:

1. **Tag-list indent splice** — Apollo enricher (pre-2026-05-08) spliced
   ``  - apollo:enriched`` (2-space) into a 0-space block list, producing
   mixed indentation that fails ``yaml.safe_load``.
2. **Unquoted-value YAML break** — older raw-tier writers emitted bare
   values starting with ``-`` or ``[`` for keys like ``title`` or
   ``organization_name``. YAML interprets these as block-sequence starts
   or flow-sequences and rejects the document.

Both functions default to dry-run (``apply=False``); idempotent on clean
trees. Ported from ``cwc/scripts/knowledge-librarian/repair_tag_indent.py``
and ``repair_yaml_value_quoting.py``.

Repair runs **before** schema validation by design: these passes work on
raw text via regex/line-walks because the corruption shapes prevent
``yaml.safe_load`` from producing a document at all; pydantic validators
are downstream consumers of already-parseable frontmatter.

Layering: L4 domain/pipeline module. Sits below schema validation
(:mod:`athenaeum.schemas`) in the read path and may import L3 services
(``filestore``, ``models``, ``provenance``, ``transcript_verify``) freely.
Some of those imports are deferred (function-local) to keep this module's
own top-level import surface light and avoid cycles with the SCC those
helpers belong to — that pattern is deliberate, not an oversight to clean up.
Factoring rule: only frontmatter-repair scans/fixes belong here; schema
*validation* (deciding whether an already-parseable value is acceptable)
belongs in :mod:`athenaeum.schemas`, not here.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from athenaeum import storage
from athenaeum.frontmatter_edit import (
    DEFAULTED_INFERRED_SOURCE,
    apply_frontmatter_scalars,
    set_frontmatter_scalar,
    witnessed_source_fields,
    yaml_scalar_literal,
)
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    ConflictError,
    DirView,
    NoCallerError,
    dir_view,
    local,
    require_writable_paths,
)

#: Storage failures that mean "this file could not be read" (the old ``OSError`` branches).
_READ_ERRORS = (OSError, local.LocalRefusal, BackendKeyError)

#: A refusal on a write is never an error entry: it propagates.
_REFUSALS = (AccessDenied, NoCallerError, local.LocalRefusal)

#: Bounded retries for a read-modify-write that loses a compare-and-swap.
_MAX_RETRIES = 5


@dataclass
class RepairReport:
    """Result of a repair scan/apply pass.

    Attributes:
        files_scanned: total ``.md`` files inspected (top-level only,
            ``_*`` files skipped — same convention as the original
            cwc scripts).
        files_changed: count that needed a fix (in dry-run, the count
            that *would* be fixed; in apply, the count that *was*).
        errors: list of ``(path, error-message)`` tuples for files that
            could not be read, parsed, or written.
        changes: list of ``(path, summary)`` tuples — one per fixed
            file. ``summary`` is a short human-readable description.
    """

    files_scanned: int = 0
    files_changed: int = 0
    errors: list[tuple[Path, str]] = field(default_factory=list)
    changes: list[tuple[Path, str]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Shared helpers


def _split_frontmatter(text: str) -> tuple[str, str] | None:
    """Return ``(frontmatter, body)`` or ``None`` if the file has none."""
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 4)
    if end < 0:
        return None
    return text[4:end], text[end + 5 :]


def _iter_wiki_files(store: storage.StoreArg):
    """Yield top-level ``*.md`` files, skipping ``_*`` (same as cwc scripts)."""
    wiki_root = storage.legacy_path(storage.merge_legacy(store, kind="wiki_root"), "wiki_root")
    names = sorted(
        m.key.name
        for m in dir_view(wiki_root).pages.list(hidden=True)
        if "/" not in m.key.name and not m.key.name.startswith("_")
    )
    for name in names:
        yield wiki_root / name


def _read_versioned(path: Path) -> tuple[str, str]:
    """``(text, version)`` of the file at *path*, the version taken before the read.

    A write racing the read therefore makes a later ``put(expect=version)`` conflict
    instead of being overwritten. Raises ``FileNotFoundError`` for a missing file and
    ``UnicodeDecodeError`` for one that is not UTF-8.
    """
    files = dir_view(path.parent).files
    found = files.meta(path.name)
    raw = files.read(path.name)
    if found is None or raw is None:
        raise FileNotFoundError(str(path))
    return raw.decode("utf-8"), found.version


def _atomic_write(path: Path, content: str, *, expect: str) -> None:
    """Write ``content`` over the page at ``path`` atomically, only if it still holds
    the version *expect* (``ConflictError`` otherwise).

    Readers see either the old content or the complete new content, never a
    truncated mix.
    """
    # Issue athenaeum#2621: every repair pass walks ``wiki/*.md``, so the
    # knowledge root is two levels above the page; refuse a read-only surface.
    require_writable_paths([path], path.parent.parent, op="repair")
    dir_view(path.parent).pages.put(path.name, content.encode("utf-8"), expect=expect)


def _repair_pages(
    store: storage.StoreArg,
    report: "RepairReport",
    plan: Callable[[Path, str], tuple[str, str] | None],
    *,
    apply: bool,
) -> None:
    """Run one repair over every top-level wiki page, planning from versioned reads.

    ``plan(path, text)`` returns ``(new_content, summary)`` for a page that needs
    the repair, or ``None`` (it records its own errors on *report*). With *apply*
    each rewrite is written with ``expect=version``; a page another writer changed
    in between is read and planned again from its fresh text (never the stale plan
    replayed), up to ``_MAX_RETRIES`` times. Only rewrites actually made (or, in a
    dry run, proposed) are counted.
    """
    for path in _iter_wiki_files(store):
        report.files_scanned += 1
        for attempt in range(_MAX_RETRIES):
            try:
                text, version = _read_versioned(path)
            except (*_READ_ERRORS, UnicodeDecodeError) as exc:
                report.errors.append((path, f"read_error: {exc}"))
                break
            planned = plan(path, text)
            if planned is None:
                break
            new_content, summary = planned
            if not apply:
                report.files_changed += 1
                report.changes.append((path, summary))
                break
            try:
                _atomic_write(path, new_content, expect=version)
            except ConflictError as exc:
                if attempt == _MAX_RETRIES - 1:
                    report.errors.append((path, f"write_error: {exc}"))
                continue
            except _REFUSALS:
                raise
            except OSError as exc:
                report.files_changed += 1
                report.changes.append((path, summary))
                report.errors.append((path, f"write_error: {exc}"))
                break
            report.files_changed += 1
            report.changes.append((path, summary))
            break


# ---------------------------------------------------------------------------
# 1. Tag-indent normalization


def _normalize_block_lists(fm: str) -> tuple[str, bool]:
    """Force every top-level scalar block-list to use 2-space dash indent.

    Skips blocks where any item has a continuation line (i.e. it's a
    map-list, not a scalar list) — those need different handling.
    """
    lines = fm.split("\n")
    out: list[str] = []
    i = 0
    changed = False
    while i < len(lines):
        line = lines[i]
        if (
            line
            and not line.startswith(" ")
            and line.endswith(":")
            and ":" in line
            and " " not in line.rstrip(":")
        ):
            j = i + 1
            block_lines: list[str] = []
            has_continuation = False
            local_changed = False
            while j < len(lines):
                nxt = lines[j]
                if not nxt:
                    break
                stripped = nxt.lstrip(" ")
                indent = len(nxt) - len(stripped)
                if stripped.startswith("- ") or stripped == "-":
                    if indent != 2:
                        local_changed = True
                    block_lines.append("  " + stripped)
                    j += 1
                    continue
                if indent > 0 and not stripped.startswith("-"):
                    has_continuation = True
                    break
                break
            if block_lines and not has_continuation:
                out.append(line)
                out.extend(block_lines)
                if local_changed:
                    changed = True
                i = j
                continue
        out.append(line)
        i += 1
    return "\n".join(out), changed


def repair_tag_indent(
    store: storage.StoreArg | None = None,
    apply: bool = False,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> RepairReport:
    """Normalize tag-list (and other top-level block-list) indentation.

    See module docstring for the corruption shape. Idempotent: files
    already at 2-space indent are left untouched.
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_path = storage.legacy_path(res, "wiki_root")
    report = RepairReport()
    if not local.probe(wiki_path).is_dir:
        report.errors.append((wiki_path, "wiki root not found"))
        return report

    def plan(path: Path, text: str) -> tuple[str, str] | None:
        parts = _split_frontmatter(text)
        if parts is None:
            return None
        fm, body = parts
        new_fm, changed = _normalize_block_lists(fm)
        if not changed:
            return None
        # Validate the rewrite parses before recording / writing
        try:
            meta = yaml.safe_load(new_fm)
        except yaml.YAMLError as exc:
            report.errors.append((path, f"still_broken: {str(exc)[:80]}"))
            return None
        if not isinstance(meta, dict):
            report.errors.append((path, "not_dict_after_parse"))
            return None
        return "---\n" + new_fm + "\n---\n" + body, "tag-indent normalized to 2-space"

    _repair_pages(wiki_path, report, plan, apply=apply)
    return report


# ---------------------------------------------------------------------------
# 2. Value-quoting repair

# Match keys (with optional dash prefix for list items) where value either:
#  (a) starts with `[` (looks like flow-sequence to YAML)
#  (b) is a bare `-` (treated as block-sequence start)
#  (c) starts with `- ` followed by content
_VALUE_QUOTING_RE = re.compile(
    r"^(\s*-?\s*)(title|organization_name|apollo_headline|current_title|current_company): "
    r"(\[[^\n]*\][^\n]*|- ?[^\n]*)$",
    re.MULTILINE,
)


def _yaml_parses(fm: str) -> bool:
    try:
        yaml.safe_load(fm)
        return True
    except yaml.YAMLError:
        return False


def _quote_subst(m: re.Match) -> str:
    indent, key, val = m.group(1), m.group(2), m.group(3)
    if val.strip() in {"-", ""}:
        return f"{indent}{key}: ''"
    esc = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'{indent}{key}: "{esc}"'


# ---------------------------------------------------------------------------
# 3. Legacy bare-slug ``source:`` migration  (issue athenaeum#97 / design-lock §5)

# Fixed mapping from the live-tree inventory in
# ``docs/design/provenance-shape.md`` §5.1. Both observed bare-slug values are
# librarian scripts — ``script:<slug>`` is the typed form. Unknown slugs
# ABORT the migration (design-lock §5.2 — no guess, no fallback).
LEGACY_SLUG_MAP: dict[str, str] = {
    "extended-tier-build": "script:extended-tier-build",
    "warm-network-detect": "script:warm-network-detect",
}

# Match a top-level ``source:`` line whose value is a bare slug
# (``[a-z][a-z0-9_-]*``, no colon — i.e. NOT already typed). Anchored to
# start-of-line so we never touch nested mapping keys.
_SOURCE_LINE_RE = re.compile(
    r"^source:[ \t]+([a-z][a-z0-9_-]*)[ \t]*$",
    re.MULTILINE,
)


@dataclass
class LegacySlugReport:
    """Result of a legacy-slug migration scan/apply pass.

    Attributes:
        files_scanned: total ``.md`` files inspected.
        would_rewrite: dry-run count of wikis that WOULD be migrated.
        rewrites_applied: apply-mode count of wikis ACTUALLY migrated.
        skipped_validation_fail: rewrites whose new typed ``source:``
            value failed :func:`provenance.parse_source` and were
            skipped. NOTE: name retained for CLI output stability; the
            check now validates ONLY the rewritten source line, not the
            full wiki frontmatter (see PR fix/migration-relax-safeguard).
        unknown_slugs: per-slug count of bare-slug values not present in
            :data:`LEGACY_SLUG_MAP`. Non-empty → migration ABORTED.
        unknown_slug_files: first 10 ``(path, slug)`` pairs for unknown
            slugs (for the error report).
        per_slug_counts: per-known-slug count of wikis affected.
        changes: ``(path, summary)`` per migrated wiki.
        errors: ``(path, error-message)`` for read/write failures.
    """

    files_scanned: int = 0
    would_rewrite: int = 0
    rewrites_applied: int = 0
    skipped_validation_fail: int = 0
    unknown_slugs: dict[str, int] = field(default_factory=dict)
    unknown_slug_files: list[tuple[Path, str]] = field(default_factory=list)
    per_slug_counts: dict[str, int] = field(default_factory=dict)
    changes: list[tuple[Path, str]] = field(default_factory=list)
    errors: list[tuple[Path, str]] = field(default_factory=list)


def migrate_legacy_source_slugs(
    store: storage.StoreArg | None = None,
    *,
    apply: bool = False,
    wiki_root: storage.LegacyWikiRoot = None,
) -> LegacySlugReport:
    """Migrate legacy bare-slug ``source:`` values to typed ``script:<slug>``.

    Walks ``wiki_root`` looking for a top-level ``source:`` line whose
    value matches the bare-slug shape (``[a-z][a-z0-9_-]*``, no colon).
    Each match is looked up in :data:`LEGACY_SLUG_MAP`:

    - Known slug → rewrite the ``source:`` line in place to the typed
      form. ONLY that line is touched; the rest of the file (frontmatter
      and body) is byte-for-byte preserved.
    - Unknown slug → collected into ``unknown_slugs`` and the migration
      is ABORTED before any rewrite is written. Per design-lock §5.2,
      this is deliberate — no guess, no partial apply.

    In ``apply`` mode, every rewrite's NEW typed source value is parsed
    via :func:`athenaeum.provenance.parse_source` BEFORE the file is
    written. Failures are recorded under ``skipped_validation_fail``
    and the original file is left intact. The check is intentionally
    narrow: only the source line changes, so only the source line is
    validated. Pre-existing frontmatter issues (e.g. unrelated invalid
    fields) do NOT block the trivial source rewrite.

    Idempotent: a typed ``source: script:extended-tier-build`` does NOT
    match :data:`_SOURCE_LINE_RE` (the regex rejects values containing a
    colon), so a re-run on a fully migrated tree finds zero candidates.
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_path = storage.legacy_path(res, "wiki_root")
    # Local import — avoids a top-level cycle between repair and provenance.
    from athenaeum.provenance import parse_source

    report = LegacySlugReport()
    if not local.probe(wiki_path).is_dir:
        report.errors.append((wiki_path, "wiki root not found"))
        return report

    # Phase 1: scan every file, classify each match. We collect ALL
    # unknown slugs across the whole tree before deciding whether to
    # apply — partial-apply on an unknown-slug tree would corrupt data.
    candidates: list[tuple[Path, str, str, str, str]] = []
    # entries: (path, version_read, new_text, slug, typed_form)

    for path in _iter_wiki_files(wiki_path):
        report.files_scanned += 1
        try:
            text, version = _read_versioned(path)
        except (*_READ_ERRORS, UnicodeDecodeError) as exc:
            report.errors.append((path, f"read_error: {exc}"))
            continue
        found = _legacy_source_edit(text)
        if found is None:
            continue
        slug, edit = found
        if edit is None:
            report.unknown_slugs[slug] = report.unknown_slugs.get(slug, 0) + 1
            if len(report.unknown_slug_files) < 10:
                report.unknown_slug_files.append((path, slug))
            continue
        new_text, typed = edit
        candidates.append((path, version, new_text, slug, typed))

    # Phase 2: if any unknown slugs were seen, ABORT. No rewrites.
    if report.unknown_slugs:
        return report

    # Phase 3: account counts (dry-run reports `would_rewrite`).
    for _path, _orig, _new, slug, _typed in candidates:
        report.per_slug_counts[slug] = report.per_slug_counts.get(slug, 0) + 1
    report.would_rewrite = len(candidates)

    if not apply:
        for path, _orig, _new, slug, typed in candidates:
            report.changes.append((path, f"{slug} -> {typed}"))
        return report

    # Phase 4: apply. Validate ONLY the new typed source value via
    # parse_source — the source line is the only thing this migration
    # changes, so it is the only thing we should gate on. Pre-existing
    # frontmatter issues (e.g. integer uid, malformed unrelated fields)
    # are out of scope for this migration and must NOT block the
    # trivial source rewrite. Skip (don't abort) on per-file failure.
    for path, version, new_text, slug, typed in candidates:
        for attempt in range(_MAX_RETRIES):
            try:
                parsed = parse_source(typed)
                if parsed is None:
                    raise ValueError("parse_source returned None")
            except Exception as exc:  # noqa: BLE001 — defensive guard
                report.skipped_validation_fail += 1
                report.errors.append((path, f"invalid_source: {str(exc)[:120]}"))
                break
            try:
                _atomic_write(path, new_text, expect=version)
            except ConflictError as exc:
                # Changed since the scan: read it again and plan from the fresh text.
                if attempt == _MAX_RETRIES - 1:
                    report.errors.append((path, f"write_error: {exc}"))
                    break
                try:
                    text, version = _read_versioned(path)
                except (*_READ_ERRORS, UnicodeDecodeError) as read_exc:
                    report.errors.append((path, f"read_error: {read_exc}"))
                    break
                found = _legacy_source_edit(text)
                if found is None or found[1] is None:
                    break  # no longer a known legacy slug: nothing left to migrate
                slug = found[0]
                new_text, typed = found[1]
                continue
            except _REFUSALS:
                raise
            except OSError as exc:
                report.errors.append((path, f"write_error: {exc}"))
                break
            report.rewrites_applied += 1
            report.changes.append((path, f"{slug} -> {typed}"))
            break

    return report


def _legacy_source_edit(text: str) -> tuple[str, tuple[str, str] | None] | None:
    """Classify the bare-slug ``source:`` line of a page's *text*.

    ``None`` when there is no frontmatter or no bare-slug ``source:`` line;
    ``(slug, None)`` for a slug missing from :data:`LEGACY_SLUG_MAP`; else
    ``(slug, (new_text, typed_form))`` where *new_text* replaces ONLY the matched line.
    """
    parts = _split_frontmatter(text)
    if parts is None:
        return None
    fm, _body = parts
    m = _SOURCE_LINE_RE.search(fm)
    if not m:
        return None
    slug = m.group(1)
    if slug not in LEGACY_SLUG_MAP:
        return slug, None
    typed = LEGACY_SLUG_MAP[slug]
    # Build new frontmatter by replacing ONLY the matched source
    # line. We preserve indentation/whitespace by reusing the
    # pre-value prefix and stripping any trailing whitespace.
    new_fm = fm[: m.start()] + f"source: {typed}" + fm[m.end() :]
    return slug, ("---\n" + new_fm + "\n---\n" + parts[1], typed)


# ---------------------------------------------------------------------------
# 4. Source backfill — re-classify DEFAULTED ``claude:inferred`` (issue athenaeum#328)

# The scalar that :func:`athenaeum.mcp_server.remember` stamps when a caller
# supplies no ``sources`` (mirrors ``mcp_server._DEFAULT_INFERRED_SOURCE``).
# Only memories carrying EXACTLY this defaulted scalar are candidates — a
# caller-declared source is never second-guessed.
#
# Issue athenaeum#2159 moved the literal DOWN to
# :data:`athenaeum.frontmatter_edit.DEFAULTED_INFERRED_SOURCE` so the L2
# intake writer can select on the same scalar (this module is L4). The name
# below is kept as the alias every existing call site — and
# ``tests/test_mcp_server.py``'s byte-identity assertion — already imports.
_DEFAULTED_INFERRED_SOURCE = DEFAULTED_INFERRED_SOURCE

# Idempotency marker written on the confirm-inferred path (§3 of the athenaeum#328
# lock). A boolean; presence means "already re-examined, no support found" so
# the pass skips the memory on every subsequent run WITHOUT changing precedence.
_INFERRED_VERIFIED_KEY = "inferred_verified"


@dataclass
class BackfillReport:
    """Result of a ``repair --backfill-sources`` scan/apply pass (issue athenaeum#328).

    Attributes:
        files_scanned: total ``*.md`` intake files inspected.
        user_stated: memories upgraded to ``user-stated`` (source scalar
            rewritten to ``user:<ref>``; resolver tier 1).
        witnessed: memories upgraded to ``witnessed`` (issue athenaeum#2159)
            — a ``user-stated`` match whose utterance ALSO attested against
            the witness ledger. A subset of what ``user_stated`` would have
            counted before this issue, not an addition to it: the two are
            mutually exclusive per memory, and both land at resolver tier 1.
            Always ``0`` when ``librarian.witness_attestation_enabled`` is
            off.
        agent_observed: memories upgraded to ``agent-observed`` (source scalar
            rewritten to ``agent-observed:<model>:<ref>``).
        confirmed_inferred: memories confirmed ``inferred`` (idempotency
            marker ``inferred_verified: true`` stamped; precedence unchanged).
        changes: ``(path, summary)`` per proposed/applied upgrade.
        skips: ``(path, reason)`` for candidates deliberately not touched
            (missing origin session, transcript unavailable, ...).
        errors: ``(path, error-message)`` for read/parse/write failures.
        resume_after: when a ``limit`` cut the batch short, the scope-relative
            path of the last memory acted on — a follow-up run continues past
            it (idempotency makes the resume implicit).
    """

    files_scanned: int = 0
    user_stated: int = 0
    witnessed: int = 0
    agent_observed: int = 0
    confirmed_inferred: int = 0
    changes: list[tuple[Path, str]] = field(default_factory=list)
    skips: list[tuple[Path, str]] = field(default_factory=list)
    errors: list[tuple[Path, str]] = field(default_factory=list)
    resume_after: str | None = None


def _iter_auto_memory_files(view: "DirView"):
    """Yield the view-relative names of ``<scope>/*.md`` intake files, skipping ``_*``.

    Auto-memory is scope-indexed (``raw/auto-memory/<scope>/<name>.md``), so the
    parent directory name IS the origin scope (and the transcript scope). Files
    beginning with ``_`` (sidecars) are skipped, matching the wiki convention.
    """
    for meta in view.files.list(pattern="*/*.md"):
        name = meta.key.name
        if name.count("/") != 1 or name.rpartition("/")[2].startswith("_"):
            continue
        yield name


# ``_yaml_scalar_literal`` / ``_set_frontmatter_scalar`` moved to
# :mod:`athenaeum.frontmatter_edit` (L1) in issue athenaeum#2159 — intake
# (L2) needs the identical two primitives for the witnessed rewrite, and a
# shared copy cannot live in an L4 module. Aliased back to their original
# private names so every call site below is unchanged; see that module's
# docstring for why the edit stays textual rather than a parse/render round
# trip.
_yaml_scalar_literal = yaml_scalar_literal
_set_frontmatter_scalar = set_frontmatter_scalar


def _extract_claim(meta: dict, body: str) -> str:
    """Return the claim text to match: ``name``/``title``, else first body line.

    The athenaeum#328 lock fixes THE CLAIM = title/name, falling back to the first
    non-frontmatter line when neither frontmatter key is present.
    """
    for key in ("name", "title"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for line in body.splitlines():
        if line.strip():
            return line.strip()
    return ""


def backfill_sources(
    auto_memory_root: Path,
    *,
    projects_root: Path | None = None,
    apply: bool = False,
    asserter: dict[str, object] | None = None,
    limit: int | None = None,
    config: dict[str, object] | None = None,
) -> BackfillReport:
    """Re-classify DEFAULTED ``claude:inferred`` memories against transcripts.

    For each auto-memory whose ``source:`` scalar is EXACTLY the defaulted
    ``claude:inferred`` (and which has not already been confirmed via
    ``inferred_verified``), locate the origin transcript via ``originSessionId``
    (+ ``originTurn``) in the scope-indexed directory and match THE CLAIM
    (``name``/``title``, fallback first body line) as a normalized substring:

    1. **User said it → ``user-stated``.** Rewrite the ``source:`` scalar to
       ``user:<session>#turn<N>`` (resolver tier 1) and set
       ``source_type: user-stated`` / ``source_ref``. ``on_behalf_of`` is
       populated from *asserter* ONLY when it yields a durable identity key
       (transcripts carry no OIDC identity, so this is usually absent).
    1a. **...and the witness ledger agrees → ``witnessed``** (issue
       athenaeum#2159, gated by ``librarian.witness_attestation_enabled``
       via *config*). When the matched utterance ALSO attests against the
       hash-chained ``athenaeum-witness`` ledger, the quartet
       ``witnessed:<session>#turn<N>`` / ``source_type: witnessed`` /
       ``source_ref`` / ``witness_ref`` replaces the ``user:`` trio. Still
       resolver tier 1 — ``witnessed`` SHARES that tier with ``user:``, it
       does not outrank it. The field mapping comes from
       :func:`athenaeum.frontmatter_edit.witnessed_source_fields`, the same
       function :func:`athenaeum.intake.persist_witnessed_source` calls, so
       the two writers produce an IDENTICAL rewrite by construction rather
       than by two transcriptions agreeing. ``on_behalf_of`` is still
       populated the same way — it records WHO asserted, which is orthogonal
       to the source token and would otherwise be silently lost for anyone
       with a configured asserter.
    2. **Derived from a tool-result artifact → ``agent-observed``.** Rewrite the
       scalar to ``agent-observed:<model>:<session-ref>`` (``model`` omitted
       when the transcript carries none) and set
       ``source_type: agent-observed`` / ``source_ref`` / ``model``.
    3. **No support found → confirm inferred.** Stamp
       ``inferred_verified: true`` (idempotency marker; precedence unchanged).

    Only provenance keys are touched — the body and all other frontmatter lines
    are preserved byte-for-byte. Idempotent: an already-upgraded memory (scalar
    no longer ``claude:inferred``) or a confirmed one (``inferred_verified``)
    is skipped. A missing/rolled-off transcript is SKIPPED with a logged reason
    (never guessed). ``dry-run`` (``apply=False``) records proposals and writes
    nothing. ``limit`` bounds the number of memories acted on per run for a
    resumable batch.
    """
    from athenaeum.config import resolve_witness_attestation_enabled
    from athenaeum.models import asserter_identity_key
    from athenaeum.provenance import parse_source
    from athenaeum.transcript_receipts import attest_user_stated_records
    from athenaeum.transcript_verify import (
        classify_backfill_records,
        read_session_records,
    )
    from athenaeum.witness_attestation import (
        AttestationIndex,
        resolve_default_witness_dir,
    )

    report = BackfillReport()
    if not local.probe(auto_memory_root).is_dir:
        report.errors.append((auto_memory_root, "auto-memory root not found"))
        return report
    mem_view = dir_view(
        auto_memory_root, external_roots=[projects_root] if projects_root is not None else []
    )
    retries_left = [True]  # whether the current attempt may still be re-planned

    # Owner asserter → on_behalf_of principal name, but ONLY when it carries a
    # durable OIDC identity key (§10 discipline: no key ⇒ no identity claim).
    on_behalf_of = ""
    if asserter and asserter_identity_key(asserter):
        name = asserter.get("name")
        if isinstance(name, str) and name.strip():
            on_behalf_of = name.strip()

    # Issue athenaeum#2159: ONE witness-ledger index for the whole pass,
    # built before the loop and never per file — the athenaeum#2158
    # read-budget discipline, and the same "build once, hold for the run"
    # shape `transcript_receipts.ReceiptRun` already uses. With the flag off
    # the ledger directory is not even resolved, let alone read, so the
    # flag-off path costs exactly what it did before this issue.
    attestation_index: AttestationIndex | None = None
    if resolve_witness_attestation_enabled(config):
        # Issue athenaeum#2333: thread the SAME config through so
        # `librarian.witness.keys` resolves identically to intake's own
        # `transcript_receipts.ReceiptRun` -- one resolution path.
        attestation_index = AttestationIndex.load(resolve_default_witness_dir(), config=config)

    acted = 0

    def process(path: Path, rel: str) -> str:
        """Plan (and with *apply* write) one memory; ``"retry"`` means plan it again.

        The memory is read at its version and written with ``expect=version``; a
        conflict undoes this attempt's counts and asks for a fresh plan.
        """
        try:
            raw = mem_view.files.read(rel)
            found = mem_view.files.meta(rel)
            if raw is None or found is None:
                raise FileNotFoundError(str(path))
            text = raw.decode("utf-8")
        except (*_READ_ERRORS, UnicodeDecodeError) as exc:
            report.errors.append((path, f"read_error: {exc}"))
            return "skip"
        parts = _split_frontmatter(text)
        if parts is None:
            return "skip"
        fm, body = parts
        try:
            meta = yaml.safe_load(fm)
        except yaml.YAMLError as exc:
            report.errors.append((path, f"unparseable_frontmatter: {str(exc)[:80]}"))
            return "skip"
        if not isinstance(meta, dict):
            return "skip"

        # Candidate gate + idempotency: only the DEFAULTED scalar, and never a
        # memory already confirmed inferred.
        if meta.get("source") != _DEFAULTED_INFERRED_SOURCE:
            return "skip"
        if meta.get(_INFERRED_VERIFIED_KEY) is True:
            return "skip"

        session_id = str(meta.get("originSessionId") or "").strip()
        if not session_id:
            report.skips.append((path, "no-origin-session"))
            return "skip"
        turn_raw = meta.get("originTurn")
        try:
            turn = int(turn_raw) if turn_raw is not None else None
        except (TypeError, ValueError):
            turn = None
        scope = path.parent.name
        claim = _extract_claim(meta, body)

        # One transcript read, two consumers: the classification, and (when
        # the witness flag is on and the claim classifies `user-stated`) the
        # witness-ledger attestation. `classify_backfill_claim` is exactly
        # this pair of calls, so the flag-off path is unchanged.
        records = read_session_records(scope, session_id, projects_root=projects_root)
        result = classify_backfill_records(records, session_id, turn, claim=claim)
        if result.channel == "unavailable":
            report.skips.append((path, "transcript-unavailable"))
            return "skip"

        # Attest only what could possibly be witnessed: a `user-stated`
        # match, with the flag on. `attest_user_stated_records` is THE same
        # function intake's receipt writer calls, so repair cannot disagree
        # with intake about which claims are witnessed.
        witness_fields: dict[str, str] | None = None
        if result.channel == "user-stated" and attestation_index is not None:
            outcome, _digest, _origin_kind = attest_user_stated_records(
                records,
                origin_session_id=session_id,
                claim=claim,
                index=attestation_index,
            )
            if outcome is not None and outcome.hit:
                witness_fields = witnessed_source_fields(
                    session_id=session_id,
                    origin_turn=turn,
                    witness_ref=outcome.witness_ref,
                )

        # Build the surgical frontmatter edit for this channel.
        new_source: str | None
        if witness_fields is not None:
            # Issue athenaeum#2159: byte-for-byte the mapping intake writes,
            # from the one shared composer.
            new_source = witness_fields["source"]
            new_fm = apply_frontmatter_scalars(fm, witness_fields)
            if on_behalf_of:
                new_fm = _set_frontmatter_scalar(
                    new_fm, "on_behalf_of", _yaml_scalar_literal(on_behalf_of)
                )
            summary = f"witnessed: source -> {new_source}"
        elif result.channel == "user-stated":
            new_source = f"user:{result.ref}"
            new_fm = _set_frontmatter_scalar(
                fm, "source", _yaml_scalar_literal(new_source)
            )
            new_fm = _set_frontmatter_scalar(new_fm, "source_type", "user-stated")
            new_fm = _set_frontmatter_scalar(
                new_fm, "source_ref", _yaml_scalar_literal(result.ref)
            )
            if on_behalf_of:
                new_fm = _set_frontmatter_scalar(
                    new_fm, "on_behalf_of", _yaml_scalar_literal(on_behalf_of)
                )
            summary = f"user-stated: source -> {new_source}"
        elif result.channel == "agent-observed":
            if result.model:
                new_source = f"agent-observed:{result.model}:{result.ref}"
            else:
                new_source = f"agent-observed:{result.ref}"
            new_fm = _set_frontmatter_scalar(
                fm, "source", _yaml_scalar_literal(new_source)
            )
            new_fm = _set_frontmatter_scalar(new_fm, "source_type", "agent-observed")
            new_fm = _set_frontmatter_scalar(
                new_fm, "source_ref", _yaml_scalar_literal(result.ref)
            )
            if result.model:
                new_fm = _set_frontmatter_scalar(
                    new_fm, "model", _yaml_scalar_literal(result.model)
                )
            summary = f"agent-observed: source -> {new_source}"
        else:  # confirm inferred
            new_source = None
            new_fm = _set_frontmatter_scalar(fm, _INFERRED_VERIFIED_KEY, "true")
            summary = "confirm-inferred: inferred_verified: true"

        # Validate the rewrite parses (and the new source scalar is legal)
        # before recording/writing — mirror the legacy-slug safeguard.
        try:
            reparsed = yaml.safe_load(new_fm)
            if not isinstance(reparsed, dict):
                raise ValueError("frontmatter no longer a mapping")
            if new_source is not None and parse_source(new_source) is None:
                raise ValueError("rewritten source failed to parse")
        except (yaml.YAMLError, ValueError) as exc:
            report.errors.append((path, f"validation_failed: {str(exc)[:80]}"))
            return "skip"

        if witness_fields is not None:
            counter = "witnessed"
        elif result.channel == "user-stated":
            counter = "user_stated"
        elif result.channel == "agent-observed":
            counter = "agent_observed"
        else:
            counter = "confirmed_inferred"
        setattr(report, counter, getattr(report, counter) + 1)
        report.changes.append((path, summary))

        if apply:
            try:
                mem_view.files.put(
                    rel,
                    ("---\n" + new_fm + "\n---\n" + body).encode("utf-8"),
                    expect=found.version,
                )
            except ConflictError as exc:
                setattr(report, counter, getattr(report, counter) - 1)
                report.changes.pop()
                if not retries_left[0]:
                    report.errors.append((path, f"write_error: {exc}"))
                    return "skip"
                return "retry"
            except _REFUSALS:
                raise
            except OSError as exc:
                report.errors.append((path, f"write_error: {exc}"))
                return "skip"
        return "acted"

    for rel in _iter_auto_memory_files(mem_view):
        path = auto_memory_root / rel
        report.files_scanned += 1
        outcome = "skip"
        for attempt in range(_MAX_RETRIES):
            retries_left[0] = attempt < _MAX_RETRIES - 1
            outcome = process(path, rel)
            if outcome != "retry":
                break
        if outcome != "acted":
            continue
        acted += 1
        if limit is not None and acted >= limit:
            report.resume_after = f"{path.parent.name}/{path.name}"
            break

    return report


def repair_value_quoting(
    store: storage.StoreArg | None = None,
    apply: bool = False,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> RepairReport:
    """Quote unquoted YAML values that break ``safe_load``.

    Only rewrites a file if the original frontmatter fails to parse AND
    the rewrite parses cleanly. Idempotent on already-clean trees.
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_path = storage.legacy_path(res, "wiki_root")
    report = RepairReport()
    if not local.probe(wiki_path).is_dir:
        report.errors.append((wiki_path, "wiki root not found"))
        return report

    def plan(path: Path, text: str) -> tuple[str, str] | None:
        parts = _split_frontmatter(text)
        if parts is None:
            return None
        fm, body = parts
        if _yaml_parses(fm):
            return None
        new_fm = _VALUE_QUOTING_RE.sub(_quote_subst, fm)
        if new_fm == fm:
            return None
        if not _yaml_parses(new_fm):
            return None
        return "---\n" + new_fm + "\n---\n" + body, "value-quoting repaired"

    _repair_pages(wiki_path, report, plan, apply=apply)
    return report


# ---------------------------------------------------------------------------
# Trailing prose after the footnote block (issue athenaeum#3539)


def repair_trailing_prose(
    store: storage.StoreArg | None = None,
    apply: bool = False,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> RepairReport:
    """Move prose that sits after a page's footnote block up above it.

    A merge that appended new paragraphs at the end of a page left them after
    the ``[^n]:`` definitions, in no section. This pass applies
    :func:`athenaeum.footnote_markers.relocate_trailing_prose` to every live
    page's body: the prose moves, paragraph by paragraph and in order, to the
    end of the text above the footnote block; the definitions stay together at
    the bottom. Nothing is reworded, merged or dropped, so the pass is lossless
    and idempotent; a page with no trailing prose is not touched. Frontmatter
    bytes are preserved verbatim. Tombstones are skipped.
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_path = storage.legacy_path(res, "wiki_root")
    from athenaeum.footnote_markers import relocate_trailing_prose
    from athenaeum.models import parse_frontmatter
    from athenaeum.page_relations import is_inactive_relation_target

    report = RepairReport()
    if not local.probe(wiki_path).is_dir:
        report.errors.append((wiki_path, "wiki root not found"))
        return report

    def plan(path: Path, text: str) -> tuple[str, str] | None:
        parts = _split_frontmatter(text)
        if parts is None:
            fm_block, body = "", text
        else:
            fm, body = parts
            fm_block = "---\n" + fm + "\n---\n"
            meta, _ = parse_frontmatter(text)
            if isinstance(meta, dict) and is_inactive_relation_target(meta):
                return None
        moved = relocate_trailing_prose(body)
        if moved == body:
            return None
        return fm_block + moved, "trailing prose moved above the footnote block"

    _repair_pages(wiki_path, report, plan, apply=apply)
    return report


# ---------------------------------------------------------------------------
# Board-retelling detector (issue athenaeum#3539)

#: Default source-path marker of a Mural board-summary raw record. A footnote
#: definition that contains it counts as one board citation. Overridable: this
#: engine ships the mechanism, a deployment decides what its records are called.
BOARD_SOURCE_MARKER = "mural-board-summary/"

#: Default floor of board citations that makes a page a retelling suspect.
BOARD_MIN_SOURCES = 10


@dataclass
class BoardRetellingReport:
    """Result of a board-retelling scan.

    ``pages`` is ``(path, uid, n_board_sources, body_chars)`` per suspect,
    most-cited first. ``flagged`` counts the pages marked ``needs_split:
    true`` (or, in a dry run, that would be).
    """

    files_scanned: int = 0
    pages: list[tuple[Path, str, int, int]] = field(default_factory=list)
    flagged: int = 0
    already_flagged: int = 0
    errors: list[tuple[Path, str]] = field(default_factory=list)


def count_marker_citations(body: str, marker: str) -> int:
    """Distinct footnote definitions in *body* whose source contains *marker*."""
    from athenaeum.footnote_markers import parse_footnote_definitions

    return sum(1 for src in parse_footnote_definitions(body).values() if marker in src)


def find_board_retellings(
    store: storage.StoreArg | None = None,
    *,
    min_sources: int = BOARD_MIN_SOURCES,
    marker: str = BOARD_SOURCE_MARKER,
    flag_for_recompile: bool = False,
    apply: bool = False,
    wiki_root: storage.LegacyWikiRoot = None,
) -> BoardRetellingReport:
    """List live pages citing at least *min_sources* board-summary records.

    Read-only unless *flag_for_recompile* and *apply* are both set, in which
    case each listed page that is not already flagged gets ``needs_split:
    true`` in its frontmatter (one surgical line edit, compare-and-swap
    write), which makes it a candidate for ``athenaeum recompile`` -- the LLM
    path that condenses and moves sections. Nothing here rewrites page prose.

    The list is a count of citations, not a judgement: a page that is genuinely
    about a workshop or engagement and cites many board summaries is listed
    too. Raising *min_sources*, or leaving such pages out, before flagging is
    the operator's call.
    """
    from athenaeum.models import parse_frontmatter
    from athenaeum.page_relations import is_inactive_relation_target

    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_path = storage.legacy_path(res, "wiki_root")
    report = BoardRetellingReport()
    if not local.probe(wiki_path).is_dir:
        report.errors.append((wiki_path, "wiki root not found"))
        return report

    for path in _iter_wiki_files(wiki_path):
        report.files_scanned += 1
        listed: tuple[Path, str, int, int] | None = None
        counted_already = False

        def unlist() -> None:
            # A compare-and-swap retry re-reads the page; if it no longer
            # qualifies it must not stay listed (or counted as flagged).
            nonlocal listed, counted_already
            if listed is not None:
                report.pages.remove(listed)
                if counted_already:
                    report.already_flagged -= 1
                listed = None
                counted_already = False

        for attempt in range(_MAX_RETRIES):
            try:
                text, version = _read_versioned(path)
            except (*_READ_ERRORS, UnicodeDecodeError) as exc:
                unlist()
                report.errors.append((path, f"read_error: {exc}"))
                break
            meta, body = parse_frontmatter(text)
            if not isinstance(meta, dict) or is_inactive_relation_target(meta):
                unlist()
                break
            n = count_marker_citations(body, marker)
            if n < min_sources:
                unlist()
                break
            already = meta.get("needs_split") is True
            if listed is None:
                listed = (path, str(meta.get("uid") or ""), n, len(body))
                report.pages.append(listed)
                if already:
                    report.already_flagged += 1
                    counted_already = True
            elif already and not counted_already:
                report.already_flagged += 1
                counted_already = True
            if not flag_for_recompile or already:
                break
            parts = _split_frontmatter(text)
            if parts is None:
                break
            if not apply:
                report.flagged += 1
                break
            fm, rest = parts
            new_text = (
                "---\n" + set_frontmatter_scalar(fm, "needs_split", "true") + "\n---\n" + rest
            )
            try:
                _atomic_write(path, new_text, expect=version)
            except ConflictError as exc:
                if attempt == _MAX_RETRIES - 1:
                    report.errors.append((path, f"write_error: {exc}"))
                continue
            except _REFUSALS:
                raise
            except OSError as exc:
                report.errors.append((path, f"write_error: {exc}"))
                break
            report.flagged += 1
            break
    report.pages.sort(key=lambda row: (-row[2], row[0].name))
    return report
