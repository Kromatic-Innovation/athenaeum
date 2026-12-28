# SPDX-License-Identifier: Apache-2.0
"""Per-claim provenance primitives.

Every CLAIM in a wiki page (a frontmatter field's value, or — eventually —
a body assertion) should be traceable to a SOURCE. This module defines:

- :class:`SourceRef` — structured source descriptor.
- :func:`parse_source` — accept either the scalar shorthand
  ``"<type>:<ref>"`` or the structured form
  ``{"type": ..., "ref": ..., "ts": ..., "confidence": ..., "notes": ...}``.
- :func:`validate_source_value` — schema-side validator helper used by
  :class:`athenaeum.schemas.WikiBase` to gate the ``source`` and
  ``field_sources`` frontmatter keys.

Format contract (issue athenaeum#90):

- Scalar: ``"<type>:<ref>"``. ``type`` is ``[a-z][a-z0-9_-]*``, ``ref`` is
  any non-empty string with no embedded newlines. Examples:
  ``"api:apollo:2026-05-07"``, ``"claude:session-2026-05-08"``,
  ``"linkedin:nadia-sorensen-0a1b2c3d"``.
- Structured: a dict with required ``type`` + ``ref`` and optional ``ts``
  (ISO-8601 string), ``confidence`` (float in [0, 1]), ``notes`` (free
  text). Extra keys are rejected so we don't silently absorb typos.

The wiki-level ``source`` is the default for any field whose key is not
present in ``field_sources``. ``field_sources`` is a dict
``{<field_name>: <scalar-or-structured>}`` of per-claim overrides.

Conflict resolution behavior (which source wins on update) is NOT defined
here — that is Lane G / athenaeum#91. This module only parses, validates, and
round-trips.

Layering: L1 (data model). No athenaeum-internal imports — only stdlib +
pydantic, making this a leaf even though it sits at L1. Factoring rule: this
module owns ONLY the ``source`` / ``field_sources`` shape (parse, validate,
round-trip); it must never decide which of two conflicting sources wins —
that policy is Lane G's, layered on top, not here.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator

from athenaeum.clock import now_iso
from athenaeum.storage import BackendKeyError, append_file, local, read_file

log = logging.getLogger(__name__)

# ``<type>:<ref>``. Type segment is restrictive (lowercase + dash + digit
# + underscore); ref is permissive but cannot contain newlines and cannot
# be empty. We anchor with ``\Z`` so a trailing newline doesn't sneak in.
_SCALAR_RE = re.compile(r"^([a-z][a-z0-9_-]*):([^\n]+)\Z")

# Note: the legacy single-token (bare-slug) ``source:`` form was retired
# after issue athenaeum#97 migrated 15,403 live-tree wikis from `<slug>` to
# `script:<slug>` on 2026-05-09 via
# ``athenaeum repair --legacy-source-slugs --apply``. New wikis MUST use
# the typed ``<type>:<ref>`` form. The migration tool itself
# (`repair.migrate_legacy_source_slugs`) keeps its own internal slug
# regex and ships unchanged for any future tree that needs it.


class SourceRef(BaseModel):
    """Structured source descriptor for a CLAIM.

    Required: ``type`` + ``ref``. Optional: ``ts`` (when the source was
    observed), ``confidence`` (0..1, source-quality estimate),
    ``notes`` (free text).
    """

    model_config = ConfigDict(extra="forbid")

    type: str
    ref: str
    ts: str | None = None
    confidence: float | None = None
    notes: str | None = None

    @field_validator("type", mode="before")
    @classmethod
    def _validate_type(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("source type must be a non-empty string")
        if not re.match(r"^[a-z][a-z0-9_-]*\Z", v):
            raise ValueError(f"source type must match [a-z][a-z0-9_-]*, got {v!r}")
        return v

    @field_validator("ref", mode="before")
    @classmethod
    def _validate_ref(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("source ref must be a non-empty string")
        if "\n" in v:
            raise ValueError("source ref must not contain newlines")
        return v

    @field_validator("confidence")
    @classmethod
    def _validate_confidence(cls, v: float | None) -> float | None:
        if v is None:
            return None
        if not 0.0 <= v <= 1.0:
            raise ValueError("confidence must be in [0, 1]")
        return v

    def to_scalar(self) -> str:
        """Render as the scalar shorthand ``<type>:<ref>``.

        Lossy when ``ts``/``confidence``/``notes`` are set — callers that
        need round-trip fidelity should keep the structured form.
        """
        return f"{self.type}:{self.ref}"


def parse_source(value: Any) -> SourceRef | None:
    """Parse a scalar or structured source value into a :class:`SourceRef`.

    Accepts:

    - ``None`` → returns ``None`` (no source attached).
    - ``str`` of form ``"<type>:<ref>"`` → split and validate.
    - ``dict`` with ``type``/``ref`` (+ optional fields) → validate.

    Raises :class:`ValueError` on malformed input (bad scalar shape,
    missing required keys, unknown extra keys, out-of-range confidence).
    """
    if value is None:
        return None
    if isinstance(value, SourceRef):
        return value
    if isinstance(value, str):
        if value == "" or value != value.strip():
            # Empty / leading / trailing whitespace = corruption signal,
            # not normal input. Reject loudly.
            raise ValueError(
                f"source scalar must be non-empty and trimmed, got {value!r}"
            )
        m = _SCALAR_RE.match(value)
        if m:
            ref_part = m.group(2)
            if ref_part != ref_part.strip():
                raise ValueError(
                    f"source ref must not have leading/trailing whitespace, got {value!r}"
                )
            return SourceRef(type=m.group(1), ref=ref_part)
        # Legacy bare-slug form retired post-athenaeum#97 migration. Callers that
        # still emit `source: <slug>` must switch to the typed
        # `<type>:<ref>` form (e.g. `script:<slug>`).
        raise ValueError(
            f"source scalar must be typed '<type>:<ref>' (e.g. "
            f"'script:extended-tier-build'); legacy bare-slug form retired "
            f"in athenaeum#97, got {value!r}"
        )
    if isinstance(value, dict):
        return SourceRef.model_validate(value)
    raise ValueError(f"source must be str, dict, or None; got {type(value).__name__}")


def validate_source_value(value: Any) -> Any:
    """Validate a frontmatter ``source`` value, return the original shape.

    Used by :class:`athenaeum.schemas.WikiBase` validators. Round-trip
    fidelity matters here: we MUST NOT replace the on-disk scalar with a
    structured dict (or vice versa) just because we parsed it. Parsing
    raises on malformed input; on success we return ``value`` unchanged
    so :func:`render_frontmatter` re-emits the same bytes.
    """
    if value is None:
        return None
    parse_source(value)  # raises on malformed
    return value


def parse_per_value_field_sources(value: Any) -> list[dict[str, Any]]:
    """Parse a per-value ``field_sources.<list_field>`` entry.

    Accepts a list of ``{"value": <any>, "source": <str|dict>}`` records.
    Each record's ``source`` must validate via :func:`parse_source`;
    ``value`` is type-unconstrained (matches the underlying list field's
    element type). Extra keys on a record are rejected.

    Returns the original list unchanged. Raises :class:`ValueError` on
    malformed input.

    Co-indexing alignment between this list and the underlying field's
    list is NOT enforced here (per design-lock §2.4 — stale entries are
    pruned at write time, not at validation).
    """
    if not isinstance(value, list):
        raise ValueError(
            f"per-value field_sources must be a list, got {type(value).__name__}"
        )
    for i, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise ValueError(
                f"per-value field_sources[{i}] must be a dict, got {type(entry).__name__}"
            )
        if "value" not in entry:
            raise ValueError(f"per-value field_sources[{i}] missing 'value' key")
        if "source" not in entry:
            raise ValueError(f"per-value field_sources[{i}] missing 'source' key")
        extra = set(entry) - {"value", "source"}
        if extra:
            raise ValueError(
                f"per-value field_sources[{i}] has unknown keys: {sorted(extra)!r}"
            )
        parse_source(entry["source"])  # raises on malformed
    return value


def validate_field_sources(value: Any) -> Any:
    """Validate a frontmatter ``field_sources`` value.

    Must be a dict with string keys. Each value is one of:

    - ``str`` or ``dict`` → legacy single-source-for-the-whole-field,
      validated via :func:`parse_source`.
    - ``list`` of ``{"value", "source"}`` records → per-value
      attribution (issue athenaeum#102), validated via
      :func:`parse_per_value_field_sources`.

    Returns the original shape unchanged on success.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"field_sources must be a dict, got {type(value).__name__}")
    for k, v in value.items():
        if not isinstance(k, str) or not k:
            raise ValueError(f"field_sources keys must be non-empty strings, got {k!r}")
        if isinstance(v, list):
            parse_per_value_field_sources(v)
        else:
            parse_source(v)  # raises on malformed
    return value


# Wrapper keys accepted by :func:`resolve_remember_sources` /
# :func:`resolve_remember_extras`. The originals (`_source`, `_field_sources`)
# hit the SourceRef surface; the extras (issue athenaeum#326) inject frontmatter
# keys on the raw file that carry channel/model/asserter provenance beside
# the SourceRef.
_REMEMBER_WIKI_SOURCE_KEYS = frozenset({"_source", "_field_sources"})
_REMEMBER_EXTRA_KEYS = frozenset(
    {"_source_type", "_source_ref", "_model", "_on_behalf_of", "_asserter"}
)
_REMEMBER_ALLOWED_KEYS = _REMEMBER_WIKI_SOURCE_KEYS | _REMEMBER_EXTRA_KEYS

# Maps a wrapper key (e.g. ``"_source_type"``) to the frontmatter key it
# writes (e.g. ``"source_type"``). Extras are injected under these names
# by :func:`athenaeum.remember._inject_provenance_frontmatter` so the
# read-side parsers (:func:`athenaeum.models.parse_asserter` etc.) find
# them.
_REMEMBER_EXTRA_KEY_MAP: dict[str, str] = {
    "_source_type": "source_type",
    "_source_ref": "source_ref",
    "_model": "model",
    "_on_behalf_of": "on_behalf_of",
    "_asserter": "asserter",
}


def _reject_bad_remember_dict(keys: set[str]) -> None:
    """Raise the standard ValueError for a malformed remember(sources=...) dict."""
    raise ValueError(
        "MCP remember(sources=...) bare-dict shape removed. "
        'Use {"_source": ...} for wiki-level, '
        '{"_field_sources": {<field>: <source>}} for per-field, or '
        "one of the channel-split extras "
        '(`_source_type`, `_source_ref`, `_model`, `_on_behalf_of`, `_asserter`). '
        "See docs/design/provenance-shape.md §4 / §10. "
        f"Got keys: {sorted(keys)!r}"
    )


def resolve_remember_sources(
    sources: Any,
) -> tuple[Any, dict | None]:
    """Disambiguate the ``remember(sources=...)`` argument shape.

    Settles design-lock §4 (``docs/design/provenance-shape.md``): the bare-dict
    heuristic that previously inspected ``{type, ref}`` keys to guess
    "structured single-source" vs "per-field map" is REMOVED. Callers
    must use explicit wrapper keys for structured input.

    Accepted shapes:

    - ``None`` → ``(None, None)``.
    - ``str`` (e.g. ``"api:apollo:2026-05-09"``) → wiki-level scalar;
      returns ``(<scalar>, None)``.
    - ``dict`` containing any combination of the following wrapper keys:

      * ``_source`` — wiki-level scalar/structured SourceRef.
      * ``_field_sources`` — per-field ``{<field>: <source>}`` map.
      * ``_source_type`` / ``_source_ref`` — origin-traced provenance
        (issue athenaeum#260 channel classification + ultimate reference).
      * ``_model`` / ``_on_behalf_of`` / ``_asserter`` — channel-split
        extras (issue athenaeum#326; see :func:`resolve_remember_extras`).

    Any bare dict (no wrapper keys) or unknown key raises
    :class:`ValueError`. Any other type raises :class:`TypeError`.

    Returns:
        ``(wiki_source, field_sources_map)`` — either entry may be
        ``None``. ``wiki_source`` is the validated scalar/structured
        source; ``field_sources_map`` is the validated per-field dict.

    Note: the channel-split extras validated here are NOT returned in
    this tuple — callers wanting them use :func:`resolve_remember_extras`
    on the same input. Split from this function to preserve the pre-athenaeum#326
    two-tuple return.
    """
    if sources is None:
        return None, None
    if isinstance(sources, str):
        validate_source_value(sources)
        return sources, None
    if isinstance(sources, dict):
        keys = set(sources.keys())
        unknown = keys - _REMEMBER_ALLOWED_KEYS
        if unknown or not keys:
            _reject_bad_remember_dict(keys)
        wiki_source: Any = None
        field_sources_map: dict | None = None
        if "_source" in sources:
            wiki_source = sources["_source"]
            validate_source_value(wiki_source)
        if "_field_sources" in sources:
            fs = sources["_field_sources"]
            if not isinstance(fs, dict):
                raise ValueError(
                    f"_field_sources must be a dict, got {type(fs).__name__}"
                )
            validate_field_sources(fs)
            field_sources_map = fs
        # Validate extras here too so a malformed asserter is caught at
        # the boundary. The values themselves are returned by
        # :func:`resolve_remember_extras`; this call is validation-only.
        _validate_remember_extras(sources)
        return wiki_source, field_sources_map
    raise TypeError(
        f"`sources` must be str, dict, or None; got {type(sources).__name__}. "
        'Use {"_source": ...}, {"_field_sources": {...}}, or the channel-split '
        "extras (`_source_type`/`_source_ref`/`_model`/`_on_behalf_of`/`_asserter`) "
        "for structured input. See docs/design/provenance-shape.md §4 / §10."
    )


def _validate_remember_extras(sources: dict[str, Any]) -> None:
    """Validate the channel-split extras on a ``remember(sources=...)`` dict.

    Fail-open at the schema layer (matches ``coerce_source_type``): a
    non-string ``_source_type`` is passed through — read-side
    :func:`athenaeum.models.coerce_source_type` will downgrade it to
    ``inferred``. The tight-schema check is on ``_asserter`` which must
    be a dict when present (or ``None`` to explicitly clear).
    """
    asserter = sources.get("_asserter")
    if asserter is not None and not isinstance(asserter, dict):
        raise ValueError(
            f"_asserter must be a dict, got {type(asserter).__name__}"
        )


def resolve_remember_extras(sources: Any) -> dict[str, Any]:
    """Return the channel-split extras to inject as frontmatter (issue athenaeum#326).

    Extracts the ``_source_type`` / ``_source_ref`` / ``_model`` /
    ``_on_behalf_of`` / ``_asserter`` wrapper keys from a
    ``remember(sources=...)`` dict and returns them keyed by the
    frontmatter names they write into (``source_type``, ``source_ref``,
    ``model``, ``on_behalf_of``, ``asserter``).

    - ``sources is None`` → ``{}``.
    - ``sources`` is a bare scalar (str) → ``{}`` — the scalar
      shorthand is a SourceRef, not an extras carrier.
    - ``sources`` is a dict → the extras subset, keyed for frontmatter
      injection.

    Malformed values raise :class:`ValueError` — same discipline as
    :func:`resolve_remember_sources`. Callers who want to be robust
    against a malformed extras block should catch and log; the MCP
    server surfaces the error to the caller.
    """
    if sources is None or isinstance(sources, str):
        return {}
    if not isinstance(sources, dict):
        raise TypeError(
            f"`sources` must be str, dict, or None; got {type(sources).__name__}"
        )
    # Re-validate here so a caller that skips resolve_remember_sources
    # still gets the asserter-must-be-dict check.
    _validate_remember_extras(sources)
    extras: dict[str, Any] = {}
    for wrapper_key, fm_key in _REMEMBER_EXTRA_KEY_MAP.items():
        if wrapper_key in sources:
            extras[fm_key] = sources[wrapper_key]
    return extras


def declared_claims(meta: Any) -> dict[str, Any]:
    """The caller-declared claims of a raw item's frontmatter, for the source label.

    A caller of ``remember`` may pass ``_asserter``, ``_on_behalf_of`` and ``_model``
    (:func:`resolve_remember_extras`); they are written to the frontmatter as
    ``asserter``, ``on_behalf_of`` and ``model``. The engine-written
    ``athenaeum_source`` label (athenaeum#3293) records them under ``declared``,
    never as its own core fields: they are what the caller said, not what the engine
    knows. Only a well-shaped value is returned (an ``asserter`` mapping, a
    non-empty string otherwise); anything else is ignored, never raised on.
    """
    if not isinstance(meta, dict):
        return {}
    claims: dict[str, Any] = {}
    asserter = meta.get("asserter")
    if isinstance(asserter, dict) and asserter:
        claims["asserter"] = dict(asserter)
    for key in ("on_behalf_of", "model"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            claims[key] = value.strip()
    return claims


# ---------------------------------------------------------------------------
# Merge provenance ledger (issue athenaeum#425)
# ---------------------------------------------------------------------------
#
# Every executed merge (either write path — ``create-merged`` or
# ``fold-into-existing``, see :func:`athenaeum.merge_resolution.resolve_merge`)
# records which source pages it relied on, in a queryable append-only JSONL
# sidecar. This is the recording + read side only; issue athenaeum#435's retraction
# cascade (walking the ledger backwards from a retracted source to every
# merge that consumed it) is a future consumer, not built here.
#
# Mirrors :mod:`athenaeum.spend`'s ledger shape (JSONL, O_APPEND + fsync,
# tolerant reader that skips a torn trailing line) but lives under
# ``wiki/`` next to ``_pending_merges.md`` — a merge record is wiki state,
# not a cache artifact, so it belongs beside the other durable sidecars
# (``_pending_merges.md``, ``_pending_merges_archive.md``) rather than under
# the cache dir.

#: Schema version stamped on every record so a future reader can migrate.
#:
#: Bumped to 2 by issue athenaeum#716 (lane 716-B): a ``fold-into-existing``
#: record now carries five additional keys (``folded_sources``,
#: ``aliases_added``, ``links_rewritten``, ``canonical_content_hash``,
#: ``coordinates_widened`` — see :func:`build_merge_provenance_record`)
#: making the record SUFFICIENT to reverse the fold, per the issue's design
#: rule ("a merge may destroy renderings, never observations"). The reader
#: (:func:`read_merge_provenance`) stays tolerant of v1 records, which
#: simply lack these keys — no migration is performed on read.
MERGE_PROVENANCE_VERSION = 2

#: Sidecar filename, alongside ``_pending_merges.md`` under ``wiki/``.
MERGE_PROVENANCE_FILENAME = "_merge_provenance.jsonl"


def default_merge_provenance_path(wiki_dir: Path) -> Path:
    """Default provenance ledger path: ``<wiki_dir>/_merge_provenance.jsonl``."""
    return Path(wiki_dir) / MERGE_PROVENANCE_FILENAME


def build_merge_provenance_record(
    *,
    merge_id: str,
    write_kind: str,
    canonical_slug: str,
    source_paths: list[str],
    ts: datetime | None = None,
    auto_applied: bool = False,
    folded_sources: list[str] | None = None,
    aliases_added: list[str] | None = None,
    links_rewritten: list[dict[str, str]] | None = None,
    canonical_content_hash: str | None = None,
    coordinates_widened: dict[str, Any] | None = None,
    widen_answers: dict[str, str] | None = None,
    coordinates_kept: dict[str, Any] | None = None,
    applied: bool = True,
    error_code: str | None = None,
    canonical_aliases: list[str] | None = None,
    canonical_pre_fold_undo: str | None = None,
    canonical_text_sha256: str | None = None,
) -> dict[str, Any]:
    """Build one merge-provenance record.

    ``applied``/``error_code`` (issue athenaeum#2072): record a RESOLUTION
    that did not actually write the fold — today, only the
    ``fold_source_already_tombstoned`` case (a tombstoned source's
    ``folded_into`` is set once and can never be re-pointed at a different
    canonical, so the fold is permanently refused and the stale proposal is
    archived without ever running). ``applied=True`` (the default — every
    pre-athenaeum#2072 caller) omits both keys entirely, so every existing
    record stays byte-identical; a caller that passes ``applied=False``
    gets ``"applied": false`` plus the refusal's ``error_code`` written so
    an auditor reading the ledger can tell this entry apart from a record
    of an actual mutation.

    ``canonical_slug`` is the target wiki page's slug (the page the sources
    were folded/merged into). ``source_paths`` are the source memory/page
    paths the merge relied on, recorded verbatim (whatever path shape
    :class:`athenaeum.pending_merges.PendingMerge.sources` carried).

    ``auto_applied`` (issue athenaeum#602): ``True`` iff this merge was finalized by
    the T2 reasoning tier's auto-finalize path
    (:func:`athenaeum.merge_resolution.resolve_merge` called with
    ``auto_applied=True``) rather than by a human clicking approve. This is
    the SINGLE durable marker distinguishing an unreviewed, machine-approved
    write from a human-approved one — always present (default ``False``) so
    every pre-athenaeum#602 and human-approved record reads unambiguously as "a human
    approved this" and every T2 auto-finalize reads unambiguously as "nobody
    reviewed this write". See ``athenaeum decisions provenance`` (:mod:`athenaeum
    ._cmd_merges`) for the human-facing surface that renders this field.

    The five ``folded_sources``/``aliases_added``/``links_rewritten``/
    ``canonical_content_hash``/``coordinates_widened`` keyword-only
    parameters are issue athenaeum#716 (lane 716-B) additions, written on a
    ``fold-into-existing`` record so it is SUFFICIENT to reverse the
    operation (the design rule: "a merge may destroy renderings, never
    observations" — fold no longer deletes a source, it tombstones it, and
    this ledger entry is what a later ``unfold`` reads to undo the body
    overwrite, the alias grant, and the inbound-link rewrite). All five
    default to ``None`` and are OMITTED from the record (not written as
    ``null``) when ``None`` — a ``create-merged`` record, which has none of
    this fold-specific detail, stays byte-identical to a pre-athenaeum#716
    record; only a ``fold-into-existing`` caller
    (:func:`athenaeum.merge_resolution.resolve_merge`) passes them:

    - ``folded_sources``: the tombstoned source paths, canonical EXCLUDED.
    - ``aliases_added``: the slugs unioned into the canonical's ``aliases:``.
    - ``links_rewritten``: one ``{"path", "from_slug", "to_slug"}`` dict per
      inbound wikilink actually rewritten (``path`` relative to wiki_root).
    - ``canonical_content_hash``: :func:`athenaeum.content_hashing.content_hash` of
      the canonical page's text AS WRITTEN BY THIS FOLD (after the body
      write and the alias write) — the comparison basis a later unfold uses
      to decide direct-unfold vs queued-diff-proposal.
    - ``widen_answers`` (issue athenaeum#2115): ``{dimension_name:
      answer_id}`` for each coordinate whose value came from an answered
      ``fold_widen_impossible`` question; ``coordinates_kept``: ``{dimension_name:
      {"kept": value, "differing": [values]}}`` for each coordinate the
      canonical kept on a human-approved fold while sources differed.
    - ``coordinates_widened``: ``{dimension_name: widened_coordinate}`` for
      every separator dimension this fold actually widened; ``{}`` when
      none were (e.g. all sources already shared the canonical's coordinate).
    """
    record: dict[str, Any] = {
        "v": MERGE_PROVENANCE_VERSION,
        "ts": now_iso(ts),
        "merge_id": merge_id,
        "write_kind": write_kind,
        "canonical_slug": canonical_slug,
        "source_paths": list(source_paths),
        "auto_applied": auto_applied,
    }
    if folded_sources is not None:
        record["folded_sources"] = list(folded_sources)
    if aliases_added is not None:
        record["aliases_added"] = list(aliases_added)
    if links_rewritten is not None:
        record["links_rewritten"] = list(links_rewritten)
    if canonical_content_hash is not None:
        record["canonical_content_hash"] = canonical_content_hash
    # athenaeum#4151: what unfold needs to take a fold's aliases back off the
    # canonical, and to restore it from its pre-image.
    if canonical_aliases is not None:
        record["canonical_aliases"] = list(canonical_aliases)
    if canonical_pre_fold_undo is not None:
        record["canonical_pre_fold_undo"] = canonical_pre_fold_undo
    if canonical_text_sha256 is not None:
        record["canonical_text_sha256"] = canonical_text_sha256
    if not applied:
        record["applied"] = False
        if error_code is not None:
            record["error_code"] = error_code
    if coordinates_widened is not None:
        record["coordinates_widened"] = dict(coordinates_widened)
    # Issue athenaeum#2115: omitted unless non-empty, so every record that
    # predates (or does not need) them stays byte-identical.
    if widen_answers:
        record["widen_answers"] = dict(widen_answers)
    if coordinates_kept:
        record["coordinates_kept"] = dict(coordinates_kept)
    return record


def _append_jsonl_line(path: Path, line: str) -> None:
    """Append one line to *path* durably (``O_APPEND`` + fsync), via
    :func:`athenaeum.storage.append_file` — one ``O_APPEND`` write and an fsync, a new
    file ``0644``, as the shared ``append_line_durable`` it replaces made it (design note
    §2.4 / §6.2)."""
    append_file(path, line.encode("utf-8"), whole_lines=True)


def _is_refusal(exc: BaseException) -> bool:
    """Whether *exc* is a storage refusal, which is a decision and never an I/O failure.

    ``AccessDenied`` is recognised by name: importing it would make this L1 module import
    ``storage.authz``, which imports ``config``, which imports this module.
    """
    return isinstance(exc, (local.LocalRefusal, BackendKeyError)) or any(
        cls.__name__ == "AccessDenied" for cls in type(exc).__mro__
    )


def record_merge_provenance(
    wiki_dir: Path,
    *,
    merge_id: str,
    write_kind: str,
    canonical_slug: str,
    source_paths: list[str],
    provenance_path: Path | None = None,
    ts: datetime | None = None,
    auto_applied: bool = False,
    folded_sources: list[str] | None = None,
    aliases_added: list[str] | None = None,
    links_rewritten: list[dict[str, str]] | None = None,
    canonical_content_hash: str | None = None,
    coordinates_widened: dict[str, Any] | None = None,
    widen_answers: dict[str, str] | None = None,
    coordinates_kept: dict[str, Any] | None = None,
    applied: bool = True,
    error_code: str | None = None,
    canonical_aliases: list[str] | None = None,
    canonical_pre_fold_undo: str | None = None,
    canonical_text_sha256: str | None = None,
) -> bool:
    """Append one provenance record for an executed merge. Best-effort.

    ``applied``/``error_code`` (issue athenaeum#2072): forwarded verbatim to
    :func:`build_merge_provenance_record` — see that function's docstring.
    ``applied=True`` (the default) omits both from the record, so every
    pre-athenaeum#2072 caller is unaffected.

    Called from :func:`athenaeum.merge_resolution.resolve_merge` on a
    successful ``approve`` (both write kinds). Never raises on an I/O failure, but a storage
    refusal (``LocalRefusal``, ``AccessDenied``, ``BackendKeyError``) propagates — a provenance
    write must not block the merge whose file-level side effects have
    already happened by the time this runs; failures are logged and
    swallowed, mirroring the spend ledger's crash-safety discipline.
    Returns ``True`` when a record was written.

    ``auto_applied`` (issue athenaeum#602): forwarded verbatim to
    :func:`build_merge_provenance_record` — see that function's docstring.

    ``folded_sources``/``aliases_added``/``links_rewritten``/
    ``canonical_content_hash``/``coordinates_widened`` (issue athenaeum#716,
    lane 716-B): forwarded verbatim to :func:`build_merge_provenance_record`
    — see that function's docstring. All default to ``None`` (omitted from
    the record), so a ``create-merged`` caller is unaffected.
    """
    try:
        record = build_merge_provenance_record(
            merge_id=merge_id,
            write_kind=write_kind,
            canonical_slug=canonical_slug,
            source_paths=source_paths,
            ts=ts,
            auto_applied=auto_applied,
            folded_sources=folded_sources,
            aliases_added=aliases_added,
            links_rewritten=links_rewritten,
            canonical_content_hash=canonical_content_hash,
            coordinates_widened=coordinates_widened,
            widen_answers=widen_answers,
            coordinates_kept=coordinates_kept,
            applied=applied,
            error_code=error_code,
            canonical_aliases=canonical_aliases,
            canonical_pre_fold_undo=canonical_pre_fold_undo,
            canonical_text_sha256=canonical_text_sha256,
        )
        target = (
            provenance_path
            if provenance_path is not None
            else default_merge_provenance_path(wiki_dir)
        )
        _append_jsonl_line(target, json.dumps(record, separators=(",", ":")) + "\n")
        return True
    except Exception as exc:  # a ledger write must never break a merge
        if _is_refusal(exc):
            # A storage refusal is a decision, not an I/O failure: it is never swallowed.
            raise
        if _is_refusal(exc):
            raise
        log.debug(
            "merge provenance ledger write skipped (%s): %s", type(exc).__name__, exc
        )
        return False


def read_merge_provenance(
    wiki_dir: Path,
    *,
    provenance_path: Path | None = None,
    canonical_slug: str | None = None,
    merge_id: str | None = None,
) -> list[dict[str, Any]]:
    """Read merge-provenance records, tolerating a torn/partial trailing line.

    Optional ``canonical_slug`` / ``merge_id`` filter the returned records
    (exact match). Returns ``[]`` when the ledger does not exist. Malformed
    lines (a crash mid-write, or hand-editing) are skipped, not fatal.
    """
    target = (
        provenance_path
        if provenance_path is not None
        else default_merge_provenance_path(wiki_dir)
    )
    try:
        raw = read_file(target)
        if raw is None:
            return []
        raw_text = raw.decode("utf-8")
    except OSError as exc:
        if _is_refusal(exc):
            raise
        return []
    records: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # torn trailing write or hand-edit; skip
        if not isinstance(record, dict):
            continue
        if canonical_slug is not None and record.get("canonical_slug") != canonical_slug:
            continue
        if merge_id is not None and record.get("merge_id") != merge_id:
            continue
        records.append(record)
    return records


__all__ = [
    "SourceRef",
    "parse_source",
    "parse_per_value_field_sources",
    "validate_source_value",
    "validate_field_sources",
    "resolve_remember_sources",
    "resolve_remember_extras",
    "declared_claims",
    "MERGE_PROVENANCE_VERSION",
    "MERGE_PROVENANCE_FILENAME",
    "default_merge_provenance_path",
    "build_merge_provenance_record",
    "record_merge_provenance",
    "read_merge_provenance",
]
