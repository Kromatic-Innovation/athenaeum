# SPDX-License-Identifier: Apache-2.0
"""Shared data-model hub: frontmatter parsing, claim metadata, and wiki entity shapes.

Contract: this is the single source of truth for what a memory/claim/wiki-page
*looks like* on disk and in memory — frontmatter parse/render
(:func:`parse_frontmatter` / :func:`render_frontmatter`), claim-level metadata
parsers (source type, claim kind, validity window, audience/access, refines/
supersedes, asserter identity), and the core dataclasses (:class:`RawFile`,
:class:`AutoMemoryFile`, :class:`WikiEntity`, :class:`EntityIndex`,
:class:`TokenUsage`, :class:`ProcessingResult`, etc.).

Factoring rule: this module holds DATA SHAPES and pure parse/coerce functions
over them — no I/O beyond trivial frontmatter (de)serialization, no network
calls, no merge/resolution/clustering *policy*. It is the L1 hub every layer
above L1 imports (config, services, pipeline, presentation); nothing here may
import from those higher layers, so a change here can ripple outward but never
loop back. Fail-open is the house style throughout: a malformed or
out-of-vocabulary field value degrades to a safe default (logged at debug/
warning) rather than raising, because a bad frontmatter value must never crash
the nightly compile.

Non-obvious invariant: many parsers here look similar (``parse_x(meta) ->
default-on-anything-wrong``) by design — this is the shared boundary where
every other module's trust in frontmatter shape is established or fails open.
Do not duplicate a parser elsewhere; add a new field's accessor here instead.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import secrets
import unicodedata
import warnings
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol, TypeVar

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

import yaml

log = logging.getLogger(__name__)


class ContentReader(Protocol):
    """How this module reads store content: through a reader its caller supplies.

    This module touches no file. The concrete reader is
    ``athenaeum.storage.facade.StorageFacade.content_reader()``, which checks,
    audits and routes every read; it lives in the storage package, which this
    module must not import (athenaeum#3486). There is no default reader: a record
    or a function that reads takes one, and a missing one is a ``TypeError``.

    ``size`` raises ``FileNotFoundError`` for a missing path. ``read`` returns at
    most *max_bytes* leading bytes (all of them when ``None``). A refusal is a
    ``PermissionError``.
    """

    def size(self, path: Path) -> int: ...

    def read(self, path: Path, max_bytes: int | None = None) -> bytes: ...


class PageReadRefusedError(PermissionError):
    """The store refused to let the entity index read a page (athenaeum#3486).

    Raised by :meth:`EntityIndex.read_page_record` instead of skipping the page: a
    page silently missing from the index would let intake create a duplicate of it.
    ``path`` is the page and ``reason`` the store's own refusal.
    """

    def __init__(self, path: Path, reason: BaseException) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"the store refused to let the index read {path}: {reason}")


def decode_text(data: bytes) -> str:
    """Decode store bytes as UTF-8 text with universal newlines.

    ``UnicodeDecodeError`` for bad bytes; ``\r\n`` and ``\r`` become ``\n``.
    """
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


# --- UID generation ---


def generate_uid() -> str:
    """Generate a 16-character lowercase-hex page UID (64 random bits).

    Pages written before athenaeum#2771 carry 8-hex uids; those stay valid and
    are never rewritten, so readers accept both widths.
    """
    # Not ``uuid.uuid4().hex[:16]``: the thirteenth hex character of a
    # version 4 uuid is always ``4`` (the version nibble), which would leave
    # only 60 random bits in a 16-character prefix. ``token_hex`` is fully random.
    return secrets.token_hex(8)


# --- Origin-traced source provenance (issue athenaeum#260, slice A of athenaeum#259) ---

# The legal ``source_type`` values for an origin-traced citation. The
# librarian must cite the ULTIMATE source of a fact — the user, an external
# URL, a permanent document, or (when nothing can be established) an honest
# ``inferred``. It must NEVER cite the raw ``auto-memory/...`` filename as the
# source. See ``policies/auto-memory-citation.md``.
#
# Channel split (issue athenaeum#326): three AI provenance channels were previously
# collapsed under ``inferred``. They are now distinguished:
#
#   ``user-stated``     — human utterance in a session.
#   ``agent-observed``  — AI derived it from in-session artifacts (file
#                         contents, tool output). Verifiable against the
#                         transcript, unlike ``model-prior``.
#   ``inferred``        — AI leap without artifact backing. Stays the
#                         fail-open default via :func:`coerce_source_type`.
#   ``model-prior``     — asserted from training-data knowledge with no
#                         session evidence. Unverifiable and silently stale
#                         past the model cutoff — ranks BELOW ``script:`` in
#                         the resolver's source-precedence taxonomy.
#   ``external``        — externally cited (URL, third-party record).
#   ``document``        — permanent document (PDF, spec, contract).
#   ``witnessed``       — issue athenaeum#2158: a ``user-stated`` utterance that
#                         additionally matched a hash-chained line in the
#                         ``athenaeum-witness`` ledger (opt-in,
#                         ``librarian.witness_attestation_enabled``). Shares
#                         tier 1 with ``user-stated`` in the resolver's
#                         source-precedence taxonomy (no rank change,
#                         operator ruling 9, epic athenaeum#2144) — nothing
#                         gates on this channel yet.
SOURCE_TYPES: frozenset[str] = frozenset(
    {
        "user-stated",
        "agent-observed",
        "external",
        "document",
        "inferred",
        "model-prior",
        "witnessed",
    }
)

# The three AI-attributed channels. All three carry a ``model:`` claim
# annotation (per issue athenaeum#326) — a `model-prior` without a model is
# untraceable to a cutoff date; an `agent-observed` without a model
# cannot be cross-checked against a specific model's known reasoning
# quirks. Callers should stamp ``model:`` when writing these channels;
# validation stays fail-open (the field is optional at the schema level).
AI_ATTRIBUTED_SOURCE_TYPES: frozenset[str] = frozenset(
    {"agent-observed", "inferred", "model-prior"}
)

# Default when origin cannot be established. ``inferred`` is the honest
# fallback — an unverifiable agent leap is labeled as such, not promoted to
# ``user-stated``.
DEFAULT_SOURCE_TYPE = "inferred"


def coerce_source_type(value: object) -> str:
    """Return a valid ``source_type``, defaulting unknown input to ``inferred``.

    Backward-compatible: legacy sources written before athenaeum#260 carry no
    ``source_type`` (``None``) and resolve to ``inferred``. A typo'd or
    out-of-vocabulary value is also coerced rather than raising — the
    citation policy is enforced at write time, and a bad value must not
    crash the nightly compile.
    """
    if isinstance(value, str) and value in SOURCE_TYPES:
        return value
    # A non-empty, out-of-vocabulary value is a real downgrade (typo or stale
    # schema) worth a breadcrumb; ``None`` / empty is the ordinary legacy path
    # and stays quiet.
    if value not in (None, ""):
        log.debug(
            "coerce_source_type: downgrading invalid source_type %r to %s",
            value,
            DEFAULT_SOURCE_TYPE,
        )
    return DEFAULT_SOURCE_TYPE


def is_filename_like_ref(ref: object) -> bool:
    """True when a ``source_ref`` looks like a raw ``auto-memory`` filename.

    The load-bearing athenaeum#260 invariant: a citation must point at the ULTIMATE
    source (session+turn / URL / document), never at the transient raw
    ``auto-memory/<scope>/<prefix>_<slug>.md`` view that retires on move
    (athenaeum#259). A ref is filename-shaped when it references the auto-memory tree
    or ends in ``.md``.
    """
    if not isinstance(ref, str) or not ref:
        return False
    lowered = ref.lower()
    return "auto-memory" in lowered or lowered.endswith(".md")


def safe_source_ref(candidate: object, fallback: str) -> str:
    """Return ``candidate`` unless it is filename-shaped, else ``fallback``.

    Enforces the athenaeum#260 invariant on the EXPLICIT path: a producer that stamps
    a raw filename into ``source_ref`` is rejected and replaced with a safe
    session-anchored fallback. Empty candidate also falls back.
    """
    if isinstance(candidate, str) and candidate and not is_filename_like_ref(candidate):
        return candidate
    if is_filename_like_ref(candidate):
        log.debug(
            "safe_source_ref: rejecting filename-shaped source_ref %r; using %r",
            candidate,
            fallback,
        )
    return fallback


# --- Model recording + asserter identity (issue athenaeum#326) ---
#
# AI-attributed claims (`agent-observed`, `inferred`, `model-prior`) carry a
# ``model:`` model-id string so provenance audits can trace a stale claim to a
# specific model cutoff. Human-attributed claims (`user-stated`) carry an
# ``asserter:`` block naming WHICH person made the claim in a way that survives
# email changes and organizational IdP swaps. Both fields are OPTIONAL and
# validated fail-open — a malformed value logs a breadcrumb and returns the
# empty/default form, matching :func:`coerce_source_type`'s "must not crash the
# nightly compile" contract.
#
# Asserter identity keys on the OIDC-guaranteed stable pair (``iss`` + ``sub``).
# Microsoft Entra's ``sub`` claim is PAIRWISE per app (RFC 9068 / OIDC-Core §8.1
# — a client that sees ``sub=X`` for a user in app A gets a DIFFERENT ``sub``
# for the same user in app B). Entra's stable per-tenant identity is
# (``tid``, ``oid``) instead — so an Entra asserter stores those under
# ``provider_ids`` and the identity-key derivation prefers them. Google, Okta,
# and every OIDC provider that respects the spec-recommended stable-``sub`` are
# keyed on (``iss``, ``sub``). ``email`` is a display snapshot — NEVER a key.


def parse_model(meta: dict[str, object] | None) -> str:
    """Return the frontmatter ``model:`` model-id, or ``""`` when absent/malformed.

    A model-id is a free-form string (e.g. ``"claude-opus-4-7"``,
    ``"gpt-5-2026-06-01"``). Fail-open: a non-string value returns ``""``
    rather than raising — the claim is still parseable, the model
    attribution is just missing.
    """
    if not meta:
        return ""
    raw = meta.get("model")
    if raw is None:
        return ""
    if not isinstance(raw, str):
        log.debug(
            "model: expected string model-id, got %r (%s); treating as absent",
            raw,
            type(raw).__name__,
        )
        return ""
    return raw.strip()


def parse_on_behalf_of(meta: dict[str, object] | None) -> str:
    """Return the frontmatter ``on_behalf_of:`` principal name, or ``""``.

    W3C PROV ``actedOnBehalfOf`` — names the responsible human principal
    when a model asserted a claim on their behalf (model asserted, human
    accountable). Fail-open: a non-string value returns ``""``.
    """
    if not meta:
        return ""
    raw = meta.get("on_behalf_of")
    if raw is None:
        return ""
    if not isinstance(raw, str):
        log.debug(
            "on_behalf_of: expected string principal name, got %r (%s); "
            "treating as absent",
            raw,
            type(raw).__name__,
        )
        return ""
    return raw.strip()


# Legal ``asserter.type`` values. Aligns with W3C PROV's Agent taxonomy
# (Person / SoftwareAgent / Organization) so future SCIM (RFC 7643)
# provisioning can correlate directly.
ASSERTER_TYPES: frozenset[str] = frozenset({"person", "software_agent", "organization"})


def parse_asserter(meta: dict[str, object] | None) -> dict[str, object]:
    """Return the frontmatter ``asserter:`` block, or ``{}`` when absent/malformed.

    Shape (issue athenaeum#326):

    .. code-block:: yaml

        asserter:
          type: person                        # person | software_agent | organization
          iss: "https://accounts.google.com"  # OIDC issuer (durable key part 1)
          sub: "1076..."                      # OIDC subject (durable key part 2)
          provider_ids:                       # optional per-provider extras
            entra_oid: "..."
            entra_tid: "..."
          email: user@example.com             # display snapshot; NEVER a key
          name: "Alice Example"               # display snapshot; NEVER a key

    Fail-open: a non-dict value returns ``{}``. Individual sub-fields with
    non-string values are dropped rather than raising — the goal is a
    round-trip guarantee for the identity fields that were correctly
    typed, not a strict schema gate.

    Round-trip fidelity is on the WRITE path (:meth:`WikiEntity.render` /
    :meth:`AutoMemoryFile.is_inactive` etc. carry the dict verbatim) —
    this parser normalizes for READ-side consumers (identity key
    derivation, email-change detection). Unknown keys pass through
    untouched so future extensions round-trip.
    """
    if not meta:
        return {}
    raw = meta.get("asserter")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        log.debug(
            "asserter: expected mapping, got %r (%s); treating as absent",
            raw,
            type(raw).__name__,
        )
        return {}
    normalized: dict[str, object] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            log.debug("asserter: non-string key %r dropped", k)
            continue
        normalized[k] = v
    a_type = normalized.get("type")
    if isinstance(a_type, str) and a_type and a_type not in ASSERTER_TYPES:
        log.debug(
            "asserter: type %r not in %s; kept for round-trip but"
            " identity-key derivation may skip provider-specific fields",
            a_type,
            sorted(ASSERTER_TYPES),
        )
    return normalized


def underscore_segment_excluded(parts: Iterable[str]) -> bool:
    """True when any path segment in *parts* starts with ``_``.

    The ONE segment rule behind the underscore-prefix convention: operational
    subdirectories (``wiki/_quarantine/``, a surface's ``_store/``) are never
    scanned as pages. ``athenaeum.search._wiki_relpath_excluded`` (the wiki
    scan), :meth:`athenaeum.storage.PageLocator.iter_surface_pages` and the index build's
    surface walk all call it, so the rule has no second copy.
    """
    return any(part.startswith("_") for part in parts)


def is_dot_page(rel: str) -> bool:
    """Whether the ``wiki/``-relative *rel* is a ``.name.md`` that search lists as a page,
    though no namespace of the store has such a name."""
    return rel.startswith(".") and rel.endswith(".md") and "/" not in rel


def is_surface_page(rel: str) -> bool:
    """Whether *rel* is a page of a location other than the wiki, as the index scan sees it.

    Any ``.md`` file that is not in a folder starting with ``_``. The check before a page is
    written (athenaeum#4002) asks this too, so it covers what search can show.
    """
    return rel.endswith(".md") and not underscore_segment_excluded(PurePosixPath(rel).parent.parts)


def asserter_identity_key(asserter: dict[str, object] | None) -> tuple[str, ...]:
    """Derive the durable identity key from an ``asserter`` block.

    Returns a tuple of ``(iss, sub)`` — or, when Microsoft Entra
    ``provider_ids`` are present, ``(iss, "entra", tid, oid)``. The Entra
    branch handles the Entra ``sub``-is-pairwise-per-app trap: the OIDC
    ``sub`` is not stable across apps for the same user, so we key on the
    tenant-scoped object id instead.

    Returns ``()`` when no durable identifier can be derived — a caller
    that keys memories by asserter should treat that as "no identity
    declared" and fall back to owner-only defaults.

    Key rules (locked by ``docs/design/provenance-shape.md`` §10):

    - Empty / non-dict asserter → ``()``.
    - Entra branch: ``iss`` set AND ``provider_ids`` carries a non-empty
      ``entra_tid`` + ``entra_oid`` → ``(iss, "entra", tid, oid)``. The
      ``sub`` value is IGNORED (pairwise per app).
    - Standard branch: non-empty ``iss`` AND non-empty ``sub`` →
      ``(iss, sub)``.
    - Anything else → ``()``.

    ``email`` is NEVER part of the key — a Google/Okta/Entra user who
    changes their email keeps the same identity key. That's the whole
    point of keying on the OIDC-durable pair.
    """
    if not isinstance(asserter, dict) or not asserter:
        return ()
    iss = asserter.get("iss")
    if not isinstance(iss, str) or not iss.strip():
        return ()
    iss = iss.strip()

    provider_ids = asserter.get("provider_ids")
    if isinstance(provider_ids, dict):
        tid = provider_ids.get("entra_tid")
        oid = provider_ids.get("entra_oid")
        if (
            isinstance(tid, str)
            and tid.strip()
            and isinstance(oid, str)
            and oid.strip()
        ):
            return (iss, "entra", tid.strip(), oid.strip())

    sub = asserter.get("sub")
    if isinstance(sub, str) and sub.strip():
        return (iss, sub.strip())
    return ()


# --- Claim kind (issue athenaeum#327) ---
#
# ``claim_kind`` classifies a claim by its EPISTEMIC shape, orthogonal to
# ``source_type`` (which classifies its ORIGIN channel). Classified once at
# intake by a cheap LLM pass (see :mod:`athenaeum.claim_kind`), stored in
# frontmatter, and round-tripped byte-for-byte by tier0 passthrough. It routes
# the resolver: an ``opinion`` pair is EVALUATIVE and must not be resolved by
# source precedence — two people may hold different, both-valid opinions — so
# the resolver keeps both with explicit attribution (``attribute_both``) rather
# than picking a precedence winner. The other kinds keep today's behavior.
#
#   ``fact``        — a verifiable state of the world ("develop tip is SHA abc").
#   ``observation`` — a first-hand report of something seen/measured.
#   ``opinion``     — an evaluative stance / preference / judgment. EVALUATIVE:
#                     different asserters may legitimately disagree.
#   ``decision``    — a timestamped choice with audit value (a pivot, a
#                     deprecation).
#   ``policy``      — a durable prescriptive rule ("always merge green PRs").
#   ``definition``  — a naming/terminology fixing ("X means Y").
#
# Absent / unrecognized => ``""`` (unclassified). Fail-open: an unclassified
# claim behaves exactly as it did before athenaeum#327 (the resolver's stance
# short-circuit does not fire; the LLM path decides as before).
CLAIM_KINDS: frozenset[str] = frozenset(
    {"fact", "observation", "opinion", "decision", "policy", "definition"}
)

# The evaluative claim kind — exported so the resolver / detector can branch on
# it without re-typing the literal. An ``opinion`` pair routes to
# ``attribute_both`` rather than a precedence winner.
OPINION_CLAIM_KIND = "opinion"


def parse_claim_kind(meta: dict[str, object] | None) -> str:
    """Return the frontmatter ``claim_kind:`` value, or ``""`` when absent/invalid.

    Fail-open (issue athenaeum#327): a missing key, a non-string value, or a value
    outside :data:`CLAIM_KINDS` all resolve to ``""`` (unclassified) rather
    than raising — an unrecognized claim_kind must never crash the compile,
    and an unclassified claim keeps pre-athenaeum#327 behavior. An out-of-vocabulary
    non-empty value logs a breadcrumb (typo / stale schema); absent/empty
    stays quiet (the ordinary legacy path).
    """
    if not meta:
        return ""
    raw = meta.get("claim_kind")
    if raw is None or raw == "":
        return ""
    if isinstance(raw, str) and raw in CLAIM_KINDS:
        return raw
    log.debug(
        "claim_kind: ignoring unrecognized value %r (not in %s); "
        "treating as unclassified",
        raw,
        sorted(CLAIM_KINDS),
    )
    return ""


def compare_asserters(
    a: dict[str, object] | None,
    b: dict[str, object] | None,
) -> str:
    """Compare two ``asserter:`` blocks → ``"same"`` / ``"different"`` / ``"unknown"``.

    Issue athenaeum#327. Uses :func:`asserter_identity_key` (the OIDC-durable
    ``(iss, sub)`` / Entra ``(iss, "entra", tid, oid)`` key) so an email
    change never re-classifies two claims as different asserters.

    - ``"unknown"`` when EITHER side yields an empty identity key (no durable
      identifier declared). This is the COMMON case for Claude-session
      intake, which carries no OIDC identity. The resolver's opinion path
      treats ``"unknown"`` as the keep-both fallback — it NEVER supersedes or
      deletes an opinion by precedence when identity is missing (athenaeum#327).
    - ``"same"`` when both keys are non-empty and equal.
    - ``"different"`` when both keys are non-empty and unequal.
    """
    key_a = asserter_identity_key(a)
    key_b = asserter_identity_key(b)
    if not key_a or not key_b:
        return "unknown"
    return "same" if key_a == key_b else "different"


def slugify(name: str) -> str:
    """Convert a name to a filesystem-safe slug."""
    slug = name.lower().strip()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = slug.strip("-")
    return slug[:60]  # cap length


# --- Frontmatter parsing ---

# The closing delimiter is followed by a line break, or ends the text (athenaeum#4151).
_FM_RE = re.compile(
    r"---\s*\r?\n(.*?)\r?\n---(?:\s*\r?\n|[^\S\r\n]*\Z)", re.DOTALL
)

#: The libyaml-backed safe loader, when this PyYAML build ships one (issue
#: athenaeum#1194). :func:`parse_frontmatter` is the hottest function in the
#: codebase: every corpus-wide surface (``entity_schema``'s class scan,
#: ``athenaeum status``, compile) pays one YAML parse per page, and on the real
#: 23.1k-page corpus the pure-Python scanner alone accounted for 25.8s of a
#: 27.5s scan. ``CSafeLoader`` does the same work in 3.0s (8.5x), verified to
#: return byte-identical results for all 23,111 live frontmatter blocks.
#:
#: ``None`` when PyYAML was built without the libyaml extension (a pure-Python
#: wheel), in which case :func:`parse_frontmatter` behaves exactly as it always
#: has. Correctness never depends on libyaml being present.
_C_SAFE_LOADER = getattr(yaml, "CSafeLoader", None)

# Issue athenaeum#2178 (option 4): log once, at debug level, whether this
# process has a libyaml-backed loader at all. This module is imported once
# per process (Python caches modules), so a single module-level call here
# already satisfies "once" with no flag/lock -- it cannot become a hot-path
# cost because it never runs again after import. A silent `None` here would
# otherwise look identical to a corpus that is merely small or slow for
# other reasons; confirming this fires on any PARTICULAR deployed host is
# explicitly out of scope for this issue.
logging.getLogger(__name__).debug(
    "athenaeum.models: _C_SAFE_LOADER=%s (libyaml %s)",
    _C_SAFE_LOADER,
    "available" if _C_SAFE_LOADER is not None else "NOT available -- pure-Python YAML fallback",
)


#: The deepest nesting the C loader is given. It recurses once per level with no limit,
#: and past some tens of thousands the process dies where no ``except`` can act.
_MAX_C_DEPTH = 1000


def _too_deep_for_c(block: str) -> bool:
    """Whether *block* could nest past :data:`_MAX_C_DEPTH`; errs towards yes.

    An upper bound from characters alone. Every flow level needs a ``[`` or a ``{``.
    Every block level needs a column of indentation, or a ``-`` or ``?`` on its line.
    """
    if len(block) <= _MAX_C_DEPTH:
        return False
    flow = block.count("[") + block.count("{")
    column = max(
        len(line) - len(line.lstrip(" \t")) + line.count("-") + line.count("?")
        for line in block.splitlines()
    )
    return flow + column > _MAX_C_DEPTH


def _as_text_on_failure(construct: Any) -> Any:
    def build(loader: Any, node: Any) -> Any:
        try:
            return construct(loader, node)
        except Exception:  # noqa: BLE001 - PyYAML raises many types on a bad value
            return loader.construct_scalar(node)

    return build


def _frontmatter_loader(base: Any) -> Any:
    """*base*, reading a value YAML cannot build as its text (athenaeum#4543).

    ``due: 2026-13-45``, ``!!int ''`` or a number of thousands of digits is one
    mistyped value: the other fields count, and no run stops over it.
    """
    loader: Any = type(f"Frontmatter{base.__name__}", (base,), {})
    for kind in ("bool", "int", "float", "timestamp"):
        tag = f"tag:yaml.org,2002:{kind}"
        loader.add_constructor(tag, _as_text_on_failure(base.yaml_constructors[tag]))
    return loader


_TEXT_SAFE_LOADER = _frontmatter_loader(yaml.SafeLoader)
_TEXT_C_SAFE_LOADER: Any = _frontmatter_loader(_C_SAFE_LOADER) if _C_SAFE_LOADER else None


def _pure_safe_load(block: str) -> Any:
    """``yaml.safe_load``, with nesting past the interpreter's limit as a ``YAMLError``."""
    try:
        return yaml.load(block, Loader=_TEXT_SAFE_LOADER)
    except RecursionError as exc:
        raise yaml.YAMLError("nested too deeply to read") from exc
    except yaml.YAMLError:
        raise
    except Exception as exc:  # anything else YAML could not build
        raise yaml.YAMLError(f"cannot be read ({type(exc).__name__})") from exc


def _safe_load_frontmatter(block: str) -> Any:
    """``yaml.safe_load`` *block*, preferring libyaml (issue athenaeum#1194).

    The two loaders agree on every construct the real corpus contains (verified
    across all 23,111 live frontmatter blocks), but they are not identical at
    the edges, and the two directions are NOT symmetric in consequence:

    - A block the pure-Python scanner accepts and the C scanner rejects (a
      lone-surrogate escape such as ``"\\ud83d\\ude00"`` is the known case)
      would be a REGRESSION: :func:`parse_frontmatter` treats an unparseable
      block as "no frontmatter at all", so the page would silently vanish from
      every index. A ``YAMLError`` from the C loader is therefore never final
      — it re-parses with the pure-Python loader and only that verdict counts.
      No page that parsed before this change can stop parsing because of it.
    - A block the C scanner accepts and the pure-Python one rejects (a tab as
      the key/value separator, ``key:<TAB>value``) is admitted. Strictly more
      frontmatter is read, never less. Zero such pages exist in the real
      corpus; the alternative — re-rejecting them to preserve the old verdict
      exactly — would mean deliberately reproducing a scanner quirk.

    Raises :exc:`yaml.YAMLError` only when BOTH loaders reject the block, so
    every caller's existing ``except yaml.YAMLError`` handling is unchanged.
    A block that could nest very deep never reaches the C loader.
    """
    if _C_SAFE_LOADER is not None and not _too_deep_for_c(block):
        try:
            return yaml.load(block, Loader=_TEXT_C_SAFE_LOADER)
        # Some constructors recurse in Python, such as a long chain of merge keys,
        # and some raise their own types: the pure-Python loader has the last word.
        except Exception:  # noqa: BLE001
            pass
    return _pure_safe_load(block)


#: What may stand before the opening fence and is no text of the note: space, blank lines,
#: invisible characters, a byte order mark, comments of HTML.
_BEFORE_FENCE = re.compile(
    "(?:[\\s\u00ad\u200b-\u200f\u2060\ufeff]+|<!--.*?-->)+", re.DOTALL
)
#: Lines that are comments in YAML, and headings in Markdown.
_HASH_LINES = re.compile(r"(?:(?:#|//)[^\n]*\n\s*)+")
#: More blocks than this at the head of a note are text.
_MAX_BLOCKS = 5


def text_start(text: str) -> int:
    """Where the first thing that is text of the note stands."""
    if text[:1] == "-":
        return 0
    before = _BEFORE_FENCE.match(text)
    return before.end() if before else 0


def frontmatter_start(text: str) -> int:
    """Where the frontmatter block of *text* starts; 0 when it has none (athenaeum#3174).

    The one place that decides it. Blank lines, spaces, invisible characters and HTML
    comments before the fence are passed over when a block that reads as fields follows.
    """
    at = text_start(text)
    if not at or not text.startswith("---", at):
        return 0
    m = _FM_RE.match(text, at)
    try:
        fields = _safe_load_frontmatter(m.group(1)) if m else None
    except yaml.YAMLError:
        return 0
    return at if fields and isinstance(fields, dict) else 0


def opens_frontmatter(text: str) -> bool:
    """Whether *text* begins with an opening fence, so that a block was meant."""
    return text.startswith("---", text_start(text))


def match_frontmatter(text: str) -> "re.Match[str] | None":
    """The frontmatter block of *text* with its fences; group 1 is what is between them."""
    return _FM_RE.match(text, frontmatter_start(text))


def note_blocks(text: str) -> tuple[list[dict[str, object]], str | None]:
    """Every block of fields at the head of the note *text*, and what stands there and was
    meant as one but cannot be read, else ``None`` (athenaeum#3174).

    A block can hide another: ``remember``, or the stamp of where a note came from, once put
    one on top of a note whose own block it did not see. A block below comment lines is seen
    too. A rule that asks what a note says of itself asks all of them.
    """
    records, unread = json_records(text)
    if records or unread is not None:
        return records, unread
    blocks: list[dict[str, object]] = []
    rest = text
    while len(blocks) < _MAX_BLOCKS:
        meta, body = parse_frontmatter(rest)
        if not isinstance(meta, dict) or not meta:
            break
        blocks.append(meta)
        rest = body
    own = any(meta.get(key) for meta in blocks for key in ("uid", "type", "name"))
    if _is_broken_block(rest, only_named=own):
        return blocks, rest
    # A block can follow comments or headings, or have the end of the first as its start.
    head = rest[text_start(rest) :]
    lines = _HASH_LINES.match(head)
    after = head[lines.end() :] if lines else head
    if lines and _is_broken_block(after, only_named=True):
        return blocks, after
    if blocks and _SAYS_WHAT_IT_IS.match(after):
        after = f"---\n{after}"
    meta, _body = parse_frontmatter(after) if lines or after is not head else ({}, "")
    if isinstance(meta, dict) and meta:
        blocks.append(meta)
    return blocks, None


#: A field that says what a note is or who may read it, at the start of a line or in braces.
_SAYS_WHAT_IT_IS = re.compile(
    r"""(?:^|[{,])[ \t]*(?:[-?][ \t]+)*["']?(?:entity_type|type|access|metadata)["']?\s*:""",
    re.IGNORECASE | re.MULTILINE,
)
_FIELD_FIRST = re.compile(r"""\s*(?:["'?&{!]|- |[^\s:#]+[ \t]*:(?:\s|$))""")


def _is_broken_block(text: str, *, only_named: bool) -> bool:
    """Whether *text* starts with a block of fields that cannot be read.

    People also draw a line with ``---``. It is a block when it names a field of
    :data:`_SAYS_WHAT_IT_IS`, with *only_named* only when it is closed too; without
    *only_named*, also when it is closed, starts with any field and does not load as a list
    or a sentence.
    """
    if not has_unreadable_frontmatter(text):
        return False
    # However its lines end.
    inner = "\n".join(text[text_start(text) :].splitlines()).partition("\n")[2]
    inner, closed, _rest = inner.partition("\n---")
    seen = "".join(char for char in inner if unicodedata.category(char) != "Cf")
    return bool(
        (_SAYS_WHAT_IT_IS.search(seen) and (closed or not only_named))
        or (
            not only_named
            and closed
            and _FIELD_FIRST.match(seen)
            and non_mapping_block_body(text) is None  # a list is text (athenaeum#4543)
        )
    )


#: How JSON starts: an object, or a list of them, whose first key is quoted. Notes also start
#: with a link of a wiki (``[[Page]]``), a field of a template (``{{date}}``) or a footnote.
_JSON_START = re.compile(
    r"""(?:\[\s*)*\{\s*(?:(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')\s*:|\}\s*(?:[\[{,\]]|\Z))"""
)
#: Keys without quotes: JSON only when one of them says what the note is.
_LOOSE_JSON_START = re.compile(r"(?:\[\s*)*\{\s*\w+\s*:")


def json_records(text: str) -> tuple[list[dict[str, object]], str | None]:
    """The records of a note in JSON: one text, or a record to a line, after any comment
    lines. With a part that cannot be read, the note as well: that part may say anything."""
    text = text[text_start(text) :]
    comments = _HASH_LINES.match(text)
    text = text[comments.end() :] if comments else text
    if not _JSON_START.match(text) and not (
        _LOOSE_JSON_START.match(text) and _SAYS_WHAT_IT_IS.search(text[:_JSON_HEAD])
    ):
        return [], None
    try:
        values, unread = [json.loads(text)], None
    except (ValueError, RecursionError):
        values, unread = [], None
        for line in map(str.strip, text.splitlines()):
            if line.startswith(("#", "//")) or line in ("", "[", "]"):
                continue
            try:
                values.append(json.loads(line.rstrip(",")))
            except (ValueError, RecursionError):
                unread = text
    found = [each for value in values for each in (value if isinstance(value, list) else [value])]
    return [each for each in found if isinstance(each, dict)], unread


#: How far a text whose keys have no quotes is looked at for such a field.
_JSON_HEAD = 4096


def unhidden(text: str) -> str:
    """The note *text* as it was meant: a block that only says where the note came from, and
    the note's own block right below it, as one. Any other text is returned as it is.

    Where both have a field the note's own one counts, but the stricter ``access:``.
    """
    first, rest = parse_frontmatter(text)
    if not isinstance(first, dict) or not first or any(first.get(k) for k in _OWN_FIELDS):
        return text
    second, body = parse_frontmatter(rest)
    if not isinstance(second, dict) or not second:
        return text
    # What the engine says of the note stands in the first block. In the note's own block
    # anybody can have written it.
    own = {key: value for key, value in second.items() if key != _ENGINE_LABEL}
    merged = {**first, **own}
    levels = [each["access"] for each in (first, second) if each.get("access")]
    if len(levels) == 2:
        merged["access"] = max(levels, key=_level)
    return render_frontmatter(merged) + "\n" + body.lstrip("\r\n")


#: The label the engine writes on a raw note (:mod:`athenaeum.access.source`).
_ENGINE_LABEL = "athenaeum_source"
#: The fields that say what a note itself is about.
_OWN_FIELDS = ("uid", "type", "name")
_LEVELS = ("open", "internal", "confidential", "personal")


def _level(access: object) -> int:
    """The rank of an ``access:`` level; one that is not known is the strictest."""
    said = str(access).strip().lower()
    return _LEVELS.index(said) if said in _LEVELS else len(_LEVELS)


def parse_frontmatter(text: str) -> tuple[dict[str, object], str]:
    """Split YAML frontmatter from body. Returns ``(metadata, body)``.

    The metadata dict has string keys and arbitrary YAML-scalar/list/dict
    values (hence ``object``). Callers that need narrower types should
    validate the fields they depend on — the schema is intentionally
    open so non-core frontmatter keys round-trip cleanly.

    Text between two ``---`` lines that is no set of fields (a sentence, a list, a
    number) is the writer's text: no metadata, and it stays in the body
    (athenaeum#4543).
    """
    m = match_frontmatter(text)
    if not m:
        return {}, text
    try:
        meta = _safe_load_frontmatter(m.group(1))
    except yaml.YAMLError:
        return {}, text
    if meta is None:  # an empty block, or one with only a comment
        meta = {}
    elif not isinstance(meta, dict):
        return {}, text
    # Coerce identity fields at the YAML boundary. PyYAML loads bare
    # all-decimal hex uids (e.g. ``19052``) and unquoted numeric names
    # as ``int`` — downstream code (schema validation, index lookup,
    # filename rendering) expects ``str``. Fixing it here keeps the
    # on-disk dict consistent with the model and removes the need for
    # int-coercion shims further down.
    for _k in ("uid", "type", "name"):
        _v = meta.get(_k)
        if isinstance(_v, int) and not isinstance(_v, bool):
            meta[_k] = str(_v)
    body = text[m.end() :]
    return meta, body


class UnreadableFrontmatterError(ValueError):
    """Text that opens with ``---`` but has no readable frontmatter block (athenaeum#4151).

    A writer that adds a block on top of such text turns the page's own fields into
    body text, so it must refuse instead.
    """


def has_unreadable_frontmatter(text: str) -> bool:
    """Whether *text* starts with a frontmatter delimiter that does not parse to a block."""
    if not opens_frontmatter(text):
        return False
    m = match_frontmatter(text)
    if not m:
        return True
    try:
        meta = _safe_load_frontmatter(m.group(1))
    except yaml.YAMLError:
        return True
    return not (meta is None or isinstance(meta, dict))


def non_mapping_block_body(text: str) -> str | None:
    """The text after a block that loads and is no set of fields, else ``None``.

    Such a block is a sentence, a list or a number. An empty value of one of those
    kinds (``[]``, ``0``) counts as an empty block, and broken YAML is not meant here.
    """
    m = match_frontmatter(text)
    if not m:
        return None
    try:
        meta = _safe_load_frontmatter(m.group(1))
    except yaml.YAMLError:
        return None
    if not meta or isinstance(meta, dict):
        return None
    return text[m.end() :]


def has_stacked_frontmatter(text: str) -> bool:
    """Whether the first frontmatter block is immediately followed by a second one."""
    m = match_frontmatter(text)
    if not m:
        return False
    meta, _ = parse_frontmatter(text[m.end() :].lstrip())
    return isinstance(meta, dict) and bool(meta)


def alias_key(alias: str) -> str:
    """What two aliases are compared by: the slug, or the name itself when slugify
    keeps nothing of it (a name in a non-Latin script)."""
    return slugify(alias) or alias


def aliases_of(meta: Mapping[str, object]) -> list[str]:
    """The ``aliases:`` of *meta* as a list; a single scalar counts as a list of one."""
    raw = meta.get("aliases")
    values = raw if isinstance(raw, list) else [raw]
    return [
        str(v)
        for v in values
        if isinstance(v, (str, int, float)) and not isinstance(v, bool) and str(v).strip()
    ]


def _construct_selective_mapping(
    block: str, wanted: frozenset[str]
) -> dict[str, object] | None:
    """Compose *block* with ``_C_SAFE_LOADER`` and construct only *wanted* keys.

    Issue athenaeum#2178 option 1: ``CParser`` (the libyaml-backed scanner+parser,
    athenaeum#1194) already builds the full YAML node graph in C -- that part is
    cheap. What is expensive is turning EVERY node into a Python object:
    :class:`~yaml.constructor.SafeConstructor`'s implicit-tag resolution
    (:meth:`~yaml.resolver.Resolver.resolve`, one regex sweep per scalar) and
    mapping/sequence/timestamp construction, all pure Python, for every key of
    every page -- including a long tail (claim lists, provenance blocks,
    nested ``sources``) a selective caller never reads.

    This walks the TOP-LEVEL mapping node only and calls
    ``loader.construct_object(value_node, deep=True)`` -- the same method
    :meth:`~yaml.constructor.BaseConstructor.construct_mapping` uses internally
    -- for just the value nodes whose key is in *wanted*. Every other
    top-level value's subtree is never constructed at all: no implicit-tag
    resolution, no nested construction, for keys the caller didn't ask for.

    ``flatten_mapping`` is called first so a ``<<`` merge key expands exactly
    as :meth:`SafeConstructor.construct_mapping` would (frontmatter in
    practice never uses YAML merge keys, but this keeps the two parsers
    behaviorally identical on the keys they share rather than assuming it).

    Returns ``{}`` for an empty document, and ``None`` for one that is no mapping (a
    bare scalar or list): that block is text, not frontmatter.
    """
    assert _C_SAFE_LOADER is not None
    loader = _TEXT_C_SAFE_LOADER(block)
    try:
        node = loader.get_single_node()
        if node is None or node.tag == "tag:yaml.org,2002:null":
            return {}
        if not isinstance(node, yaml.MappingNode):
            return None
        loader.flatten_mapping(node)
        result: dict[str, object] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=True)
            try:
                selected = key in wanted
            except TypeError as exc:
                # An unhashable top-level key (a list or mapping used as a
                # key, YAML's `? [a, b]` form). SafeConstructor.construct_mapping
                # raises ConstructorError("found unhashable key") here, which
                # parse_frontmatter catches and fails open to {} -- but this
                # function does its own membership test BEFORE constructing the
                # mapping, so the unhashable value reaches `in wanted` first and
                # would escape as a bare TypeError. Re-raise as the YAMLError
                # the caller's fallback already handles, so a malformed page is
                # skipped exactly as the full parse skips it rather than
                # crashing a whole index build (Seer review on PR athenaeum#2271).
                raise yaml.constructor.ConstructorError(
                    None, None, f"found unhashable key: {exc}", key_node.start_mark
                ) from exc
            if selected:
                result[key] = loader.construct_object(value_node, deep=True)
        return result
    finally:
        loader.dispose()


def parse_frontmatter_selective(
    text: str, keys: "Iterable[str]"
) -> tuple[dict[str, object], str]:
    """Like :func:`parse_frontmatter`, but constructs only *keys* (athenaeum#2178).

    Opt-in per caller, NEVER a drop-in replacement for :func:`parse_frontmatter`:
    the returned dict holds only the requested keys that are actually present
    on the page -- a key the caller didn't ask for is never in the result,
    even when the page has it. Per the issue's AC2, that subset counts as
    "identical" to what :func:`parse_frontmatter` would return, provided the
    caller requests every key its own logic depends on. In particular:

    - Request ``"metadata"`` too if the caller relies on
      :func:`resolve_page_type`'s ``metadata.type`` fallback -- requesting
      only ``"type"`` silently drops that fallback.
    - The ``uid``/``type``/``name`` int-to-str identity-field coercion
      :func:`parse_frontmatter` applies is applied here identically, but only
      to whichever of those three keys the caller actually requested.

    Falls back to a full parse + key-filter when no C loader is available
    (``_C_SAFE_LOADER is None``) or when the C loader rejects the block (same
    fallback discipline as :func:`_safe_load_frontmatter`: a block the C
    scanner rejects re-parses with the pure-Python loader, and only that
    verdict counts) -- correctness never depends on libyaml, only the speedup
    does.
    """
    m = match_frontmatter(text)
    if not m:
        return {}, text
    body = text[m.end() :]
    wanted = frozenset(keys)
    block = m.group(1)

    def _fallback_full_parse() -> dict[str, object] | None:
        try:
            full = _pure_safe_load(block)
        except yaml.YAMLError:
            return None
        if full is None:
            return {}
        if not isinstance(full, dict):
            return None
        return {k: v for k, v in full.items() if k in wanted}

    meta: dict[str, object] | None
    if _C_SAFE_LOADER is None or _too_deep_for_c(block):
        meta = _fallback_full_parse()
    else:
        try:
            meta = _construct_selective_mapping(block, wanted)
        except Exception:  # noqa: BLE001 - as in _safe_load_frontmatter
            meta = _fallback_full_parse()
    if meta is None:
        return {}, text

    for _k in ("uid", "type", "name"):
        _v = meta.get(_k)
        if isinstance(_v, int) and not isinstance(_v, bool):
            meta[_k] = str(_v)
    return meta, body


#: Pages left out because an identity field is there with no value.
_BLANK_IDENTITY_PAGES: set[Path] = set()


def identity_of(path: Path, meta: dict) -> tuple[str, list[str]]:
    """The uid and aliases of a page to index it by, whatever its YAML holds.

    A uid that is no text reads as none and an alias as text. The page stays in
    the index under its name, so a later mention finds it instead of creating a
    second page; it is warned about once and counted.
    """
    uid, aliases = meta.get("uid", ""), meta.get("aliases", [])
    listed = isinstance(aliases, list) and all(a is None or isinstance(a, str) for a in aliases)
    if (not isinstance(uid, str) or not (listed or isinstance(aliases, str))) and (
        path not in _BLANK_IDENTITY_PAGES
    ):
        log.warning("%s: uid: or aliases: has no usable value; indexed without it", path)
        _BLANK_IDENTITY_PAGES.add(path)
    return uid if isinstance(uid, str) else "", aliases_of(meta)


def blank_identity_pages() -> int:
    """Pages :func:`identity_of` found unusably identified since the last reset."""
    return len(_BLANK_IDENTITY_PAGES)


def reset_blank_identity_pages() -> None:
    _BLANK_IDENTITY_PAGES.clear()


def resolve_page_type(meta: dict[str, object] | None) -> str:
    """Return a page's entity class (``type:``), with a documented precedence.

    Issue athenaeum#964: ``type`` appears both top-level (``type: person``, the
    documented shape) and — on some pages — nested under ``metadata:``
    (``metadata: {type: person}``). Precedence: a non-empty top-level
    ``type`` wins; a non-empty ``metadata.type`` is used only when the
    top-level key is absent/empty; otherwise ``""``. This is the ONE place
    that precedence is decided — the type-filter code path in
    :mod:`athenaeum.search` and the entity-class resolver in
    :mod:`athenaeum.entity_schema` both call this rather than reading
    ``meta.get("type")`` directly, so a page authored either way is found by
    the same filter value.
    """
    if not meta:
        return ""
    top = meta.get("type")
    if isinstance(top, str) and top.strip():
        return top.strip()
    nested = meta.get("metadata")
    if isinstance(nested, dict):
        inner = nested.get("type")
        if isinstance(inner, str) and inner.strip():
            return inner.strip()
    return ""


def parse_refines(meta: dict[str, object] | None) -> list[str]:
    """Coerce a frontmatter ``refines:`` value into a clean list of slugs.

    Accepts:
    - ``None`` / missing key → ``[]``.
    - ``list[str]`` of memory ``name:`` slugs (the documented shape).

    Raises:
        ValueError: when ``refines`` is present but not a list, or any
            entry is not a non-empty string. The frontmatter is a
            durable contract — a typo (``refines: name-x`` rendered as a
            scalar) should be loud, not silent.
    """
    if not meta:
        return []
    raw = meta.get("refines")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(
            f"refines must be a list of memory name slugs, got {type(raw).__name__}"
        )
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(
                f"refines entries must be non-empty strings, got {entry!r}"
            )
        out.append(entry.strip())
    return out


def parse_merge_rejected_with(meta: dict[str, object] | None) -> list[str]:
    """Coerce a frontmatter ``merge_rejected_with:`` value into a clean list of slugs.

    Issue athenaeum#715: the HONEST, non-directional counterpart to
    ``refines:``. Written by :func:`athenaeum.merge_resolution.resolve_merge`
    when a human REJECTS a merge proposal — recording "these two are NOT
    the same claim" without fabricating a directional relationship
    (``refines:`` is reserved for a genuine specialization verdict and
    must never be written to record a rejection). Follows
    :func:`parse_refines`'s exact conventions.

    Accepts:
    - ``None`` / missing key → ``[]``.
    - ``list[str]`` of memory ``name:`` slugs (the documented shape).

    Raises:
        ValueError: when ``merge_rejected_with`` is present but not a
            list, or any entry is not a non-empty string. The frontmatter
            is a durable contract — a typo rendered as a scalar should be
            loud, not silent.
    """
    if not meta:
        return []
    raw = meta.get("merge_rejected_with")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(
            "merge_rejected_with must be a list of memory name slugs, got "
            f"{type(raw).__name__}"
        )
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(
                f"merge_rejected_with entries must be non-empty strings, got {entry!r}"
            )
        out.append(entry.strip())
    return out


def parse_supersedes(meta: dict[str, object] | None) -> list[dict[str, str]]:
    """Coerce a frontmatter ``supersedes:`` value into a list of records.

    Accepts:
    - ``None`` / missing key → ``[]``.
    - ``list[dict]`` of ``{name, as_of, reason}`` records. ``name`` is
      required and must be a non-empty string. ``as_of`` and ``reason``
      are optional; missing values are stored as empty strings so
      downstream consumers can rely on the keys existing.

    Raises:
        ValueError: when ``supersedes`` is not a list, an entry is not a
            mapping, or an entry lacks a non-empty ``name`` key.
    """
    if not meta:
        return []
    raw = meta.get("supersedes")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(
            f"supersedes must be a list of records, got {type(raw).__name__}"
        )
    out: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError(
                f"supersedes entries must be mappings, got {type(entry).__name__}"
            )
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("supersedes entries require a non-empty 'name' key")
        as_of = entry.get("as_of", "")
        reason = entry.get("reason", "")
        out.append(
            {
                "name": name.strip(),
                "as_of": str(as_of) if as_of is not None else "",
                "reason": str(reason) if reason is not None else "",
            }
        )
    return out


def parse_superseded_by(meta: Mapping[str, object] | None) -> str:
    """Return the frontmatter ``superseded_by`` pointer (winner name slug), or "".

    Set by the resolver's keep_a/keep_b enactment on the LOSING member to
    mark it as valid-then-replaced history. Non-empty => the member is
    inactive for C3 merge-compile purposes (:meth:`AutoMemoryFile.is_inactive`
    / :func:`is_inactive_memory`) but preserved on disk.

    As of issue athenaeum#1493, recall does NOT treat non-empty as an exclusion
    reason — that was the pre-athenaeum#1493 behavior this docstring used to
    describe. Recall visibility uses its own local predicate
    (:func:`athenaeum.search._is_recall_inactive`), which deliberately keeps a
    superseded page indexed/scanned; :mod:`athenaeum.recall_service` demotes it
    below its replacement and marks it in the rendered hit instead of
    excluding it, so the two "inactive" concepts (compile vs. recall) are no
    longer in lockstep for this one field. Tolerant: a non-string value
    coerces to its str form; missing => "".
    """
    if not meta:
        return ""
    raw = meta.get("superseded_by")
    if raw is None:
        return ""
    return str(raw).strip()


def parse_deprecated(meta: Mapping[str, object] | None) -> bool:
    """Return the truthy ``deprecated`` frontmatter flag (deprecate_both, athenaeum#191).

    Accepts a real bool, or a string variant (``true``/``1``/``yes``,
    case-insensitive); any other truthy value coerces via ``bool``.
    Missing / falsey => ``False``.
    """
    if not meta:
        return False
    dep = meta.get("deprecated")
    if isinstance(dep, bool):
        return dep
    if isinstance(dep, str):
        return dep.strip().lower() in ("true", "1", "yes")
    return bool(dep)


# --- Tombstone representation (issue athenaeum#716, lane 716-A) ---
#
# "A merge may destroy renderings, never observations": when wiki-dedup folds
# one page's content into another, the source page must stay on disk (never
# ``git rm``-ed) but become a TOMBSTONE — excluded from every index, invisible
# to recall, and never (re-)embedded. This lane builds the REPRESENTATION and
# the exclusion only; a later lane (716-B) is what makes
# ``merge_resolution._apply_fold_into_existing`` write one instead of deleting
# the source.

#: Frontmatter key already defined by :mod:`athenaeum.pii` (``FOLDED_INTO_FIELD``,
#: issue athenaeum#850's bounce-mark fold) for "this record's mark has been folded
#: onto another record, never deleted." Issue athenaeum#716 reuses the SAME
#: key/spelling for the wiki-page fold tombstone, so this is the one canonical
#: definition — :mod:`athenaeum.pii` imports and re-exports this name rather
#: than keeping its own second spelling (both modules are otherwise unrelated
#: in scope; this module is the shared L1 frontmatter-vocabulary hub the two
#: converge on).
FOLDED_INTO_FIELD = "folded_into"

#: ``status:`` value stamped on a tombstone. ``status:`` is already used
#: elsewhere for a DIFFERENT page state — :data:`athenaeum.merge.CONTRADICTION_STATUS_FLAGGED`
#: / :data:`athenaeum.verdict_effects.CONTRADICTION_STATUS_FLAGGED` both write
#: ``"contradiction-flagged"`` to this same key on an auto-memory page. Grepped
#: before claiming the key: ``"folded"`` is an ADDITIONAL value, not a
#: collision — a page is in one state or the other, never both, and nothing
#: in this codebase treats ``status`` as exclusively a contradiction marker.
TOMBSTONE_STATUS = "folded"


def stamp_tombstone(meta: dict[str, object], folded_into: str) -> dict[str, object]:
    """Return a COPY of *meta* stamped as a tombstone folded into *folded_into*.

    Sets the three frontmatter keys the athenaeum#716 tombstone representation
    requires: ``status: folded`` (:data:`TOMBSTONE_STATUS`), ``folded_into:
    <folded_into>`` (:data:`FOLDED_INTO_FIELD`), and ``embedded: false`` (the
    per-page corpus-exclusion override every index build/scan consults — see
    :mod:`athenaeum.storage`'s ``page_embedding_disabled`` / ``page_is_embedded``).
    Pure: *meta* is not mutated in place, so a caller can inspect the stamped
    result before deciding whether/when to persist it.
    """
    stamped = dict(meta)
    stamped["status"] = TOMBSTONE_STATUS
    stamped[FOLDED_INTO_FIELD] = folded_into
    stamped["embedded"] = False
    return stamped


#: ``status:`` value of a page an operator retired reversibly (athenaeum#3560).
#: A tombstone kind (listed in :data:`TOMBSTONE_STATUSES`): ``athenaeum retire
#: --restore`` brings it back byte for byte.
RETIRED_STATUS = "retired"


def is_retired(meta: Mapping[str, object] | None) -> bool:
    """Whether *meta* is a reversibly retired page (``status: retired``)."""
    return bool(meta) and meta.get("status") == RETIRED_STATUS  # type: ignore[union-attr]


#: ``status:`` values that mark a page as a tombstone. The single extension
#: point for a new tombstone kind: add its status here and every
#: tombstone-aware path picks it up.
TOMBSTONE_STATUSES: tuple[str, ...] = (TOMBSTONE_STATUS, RETIRED_STATUS)


def is_tombstone(meta: Mapping[str, object] | None) -> bool:
    """Whether *meta* is a tombstone — issues athenaeum#716, athenaeum#3541.

    A page is a tombstone when its ``status`` is one of
    :data:`TOMBSTONE_STATUSES` (``folded``, ``retired``), OR when it carries a non-blank
    ``folded_into:`` target whatever its ``status`` says. The second arm is
    deliberate: a post-compile pass once overwrote ``status: folded`` with
    ``contradiction-flagged`` on pages that already had a fold target, and
    ``folded_into`` is the fold's own, never-reused marker.
    """
    if not meta:
        return False
    if meta.get("status") in TOMBSTONE_STATUSES:
        return True
    target = meta.get(FOLDED_INTO_FIELD)
    return isinstance(target, str) and bool(target.strip())


def tombstone_target(meta: Mapping[str, object] | None) -> str | None:
    """The slug a tombstone page was folded into, or ``None``.

    ``None`` both when *meta* is not a tombstone (:func:`is_tombstone` is
    ``False``) and when it is one but ``folded_into`` is missing, blank, or
    non-string — a malformed tombstone fails open to "no known target" rather
    than raising, matching this module's house fail-open style.
    """
    if not is_tombstone(meta):
        return None
    target = meta.get(FOLDED_INTO_FIELD) if meta else None
    return target if isinstance(target, str) and target.strip() else None


# --- Claim-level temporal validity (issue athenaeum#308, slice 1) ---
#
# ``valid_from:`` / ``valid_until:`` are optional ISO-8601 date frontmatter
# fields declaring the real-world window over which a claim is true. They sit
# BESIDE ``source:`` provenance (which answers *where/when ingested*, not *over
# what window valid*) — the bi-temporal split from Zep/Graphiti. Slice 1 makes
# the READER honor a ``valid_until`` set by a human or the resolver; slice 2
# (shipped) has the resolver auto-stamp the interval on a temporal supersession
# (``resolutions.enact_resolution`` — see ``docs/design/provenance-shape.md`` §8.4).
# Slice 3 (this change) threads the ``as_of`` parameter out to an operator-facing
# ``--as-of DATE`` recall view (``search.build_index`` / ``query`` + the CLI
# ``recall`` / ``reindex`` commands) — a read-only historical rewind
# through the upper bound + athenaeum#191 tombstones. The lower bound (``valid_from``)
# stays ungated (it would collide with athenaeum#324's disjoint detector — see
# :func:`is_inactive_memory`). See ``docs/design/provenance-shape.md`` §8.


def _coerce_iso_date(value: object) -> date | None:
    """Coerce a frontmatter value to a :class:`datetime.date`, or ``None``.

    Fail-OPEN (issue athenaeum#308): a missing, empty, or UNPARSEABLE value returns
    ``None`` (treated as an open bound / no constraint), mirroring
    :func:`coerce_source_type`'s "must not crash the nightly compile" contract.
    Silently dropping a page on a bad date is worse than keeping it visible for
    a knowledge base, so a malformed date is logged and treated as absent.

    Accepts a real :class:`datetime.date` (YAML auto-parses a bare
    ``YYYY-MM-DD`` scalar into one) or an ISO-8601 ``YYYY-MM-DD`` string
    (e.g. a quoted date). Anything else => ``None`` + a debug breadcrumb.
    """
    if value is None or value == "":
        return None
    # ``datetime`` subclasses ``date`` — reduce to a bare date so a later
    # ``as_of`` (a ``date``) comparison never hits the date-vs-datetime
    # TypeError. Slice 1 is date-resolution; any time component is dropped.
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            log.debug(
                "temporal-validity: unparseable ISO date %r; treating as open "
                "(fail-open, claim stays active)",
                value,
            )
            return None
    log.debug(
        "temporal-validity: non-date value %r for a validity bound; treating "
        "as open (fail-open, claim stays active)",
        value,
    )
    return None


def parse_valid_from(meta: Mapping[str, object] | None) -> date | None:
    """Return the frontmatter ``valid_from`` as a date, or ``None`` (open lower bound).

    Fail-open: missing / unparseable => ``None`` (valid since always). Parsed for
    round-trip and for athenaeum#324's disjoint-validity comparison
    (:func:`validity_windows_disjoint`), but deliberately NOT part of the
    ``is_inactive_memory`` active predicate — see that function for why the lower
    bound stays ungated.
    """
    if not meta:
        return None
    return _coerce_iso_date(meta.get("valid_from"))


def parse_valid_until(meta: Mapping[str, object] | None) -> date | None:
    """Return the frontmatter ``valid_until`` as a date, or ``None`` (open upper bound).

    Fail-open: missing / unparseable => ``None`` (open interval, still valid).
    ``valid_until`` is the LAST date the claim was valid (inclusive).
    """
    if not meta:
        return None
    return _coerce_iso_date(meta.get("valid_until"))


def validity_bound_str(meta: dict[str, object] | None, key: str) -> str:
    """Return a ``valid_from`` / ``valid_until`` bound NORMALIZED to ``YYYY-MM-DD``.

    Used at :class:`AutoMemoryFile` construction to store the bound so the
    dataclass predicate (:meth:`AutoMemoryFile.is_inactive`, which re-parses this
    string) reaches the SAME verdict the dict predicate
    (:func:`is_inactive_memory`) reaches parsing the raw ``meta`` value directly.

    Critically, the bound is run through the SAME :func:`_coerce_iso_date` the
    dict path uses and re-emitted as an ISO date string, rather than a naive
    ``str(raw)``. ``str(raw)`` diverged from the dict path on two reachable YAML
    types: a ``datetime`` (``2026-06-30 12:00:00`` → ``str`` is not
    ``fromisoformat``-parseable → fail-open, but the dict path ``.date()``
    honors it) and an ``int`` (``20260630`` → ``str`` parses as a bogus date,
    but the dict path returns ``None``). Normalizing here makes both predicates
    parse identical text and agree on ``date``/``datetime``/``int``/``str``/
    malformed inputs. A genuinely unparseable value normalizes to ``""``
    (fail-open — the claim stays active), matching the dict path's ``None``.
    """
    if not meta:
        return ""
    coerced = _coerce_iso_date(meta.get(key))
    return coerced.isoformat() if coerced is not None else ""


def valid_until_expired(
    meta: dict[str, object] | None, as_of: date | None = None
) -> bool:
    """True when ``valid_until`` is strictly in the past relative to ``as_of``.

    The single shared upper-bound predicate wired into BOTH
    :func:`is_inactive_memory` (dict path, recall) and
    :meth:`AutoMemoryFile.is_inactive` (dataclass path, C3 compile) so they stay
    in lockstep. ``as_of`` defaults to :func:`date.today` — pass an explicit
    date (slice 3's ``--as-of``) to rewind the view. Open upper bound (absent /
    malformed ``valid_until``) => ``False`` (still valid). Inclusive last-valid
    date: inactive iff ``as_of > valid_until``.
    """
    until = parse_valid_until(meta)
    if until is None:
        return False
    return (as_of or date.today()) > until


# --- Staleness axis: observed_at (issue athenaeum#424) ---
#
# ``observed_at:`` is a THIRD date-ish frontmatter field, distinct from both
# ``created``/``updated`` (write-time bookkeeping) and ``valid_from``/
# ``valid_until`` (the claim-VALIDITY window, athenaeum#308). A standing-state fact
# ("Acme has 40 employees") is true-WHEN-OBSERVED, not necessarily
# currently-true — ``observed_at`` records the former without asserting the
# latter. Data-model + validation only here (this issue); no reader treats
# an old ``observed_at`` as inactive — that policy call is out of scope
# (would belong with athenaeum#433's enforcement work, not this data-model issue).


def parse_observed_at(meta: dict[str, object] | None) -> date | None:
    """Return the frontmatter ``observed_at`` as a date, or ``None`` if absent/unparseable.

    Fail-open, same posture as :func:`parse_valid_from` /
    :func:`parse_valid_until`: a missing, empty, or unparseable value
    returns ``None`` rather than raising.

    Intentional, retained helper (issue athenaeum#539 settling of §4.4). It has no
    in-repo caller today but is the documented parser for the ``observed_at``
    staleness axis — see ``docs/design/memory-taxonomy.md`` §5, which names it — and
    is the read-side companion to ``parse_valid_from`` / ``parse_valid_until``.
    Kept as an intentional internal helper (not on the stable ``__all__``
    surface); not dead.
    """
    if not meta:
        return None
    return _coerce_iso_date(meta.get("observed_at"))


def is_inactive_memory(
    meta: dict[str, object] | None, as_of: date | None = None
) -> bool:
    """True when a memory file is marked inactive and must not surface as a live claim.

    Inactive == frontmatter declares ANY of: a non-empty ``superseded_by``
    (keep_a/keep_b loser, issue athenaeum#191), a truthy ``deprecated`` flag
    (deprecate_both, issue athenaeum#191), OR a ``valid_until`` in the past relative to
    ``as_of`` (claim-level temporal validity, issue athenaeum#308). Inactive members are
    preserved on disk for audit but are skipped by recall (search index) and by
    the C3 merge compile so their claims drop out of the live wiki.

    ``as_of`` defaults to today; the past-``valid_until`` disjunct filters
    expired claims by default. An absent or malformed ``valid_until`` is an open
    interval (fail-open — the claim stays active).

    Note the predicate keys on the UPPER bound only. The lower bound
    (``valid_from``) is intentionally NOT gated here: issue athenaeum#324's
    disjoint-validity detector short-circuit relies on a future-dated member
    (``valid_from`` after today) remaining active so a sequential/disjoint pair
    can form — a not-yet-valid claim is a recorded FUTURE state, not a hidden
    one. Slice 3's ``as_of`` rewind therefore views history through the upper
    bound and the athenaeum#191 tombstones (both honored below), which is where the
    supersession-as-interval value lives.
    """
    if not meta:
        return False
    if parse_superseded_by(meta):
        return True
    if parse_deprecated(meta):
        return True
    return valid_until_expired(meta, as_of)


def validity_windows_disjoint(
    meta_a: Mapping[str, object] | None, meta_b: Mapping[str, object] | None
) -> bool:
    """True when two claims' validity windows cannot overlap in time (issue athenaeum#324).

    Two claims are DISJOINT — sequential states of the world that cannot
    contradict (A true through March, B true from April) — iff one side has a
    CLOSED upper bound (``valid_until``) ending strictly before the other side's
    lower bound (``valid_from``) begins::

        a_until is not None and b_from is not None and a_until < b_from
        # OR the symmetric
        b_until is not None and a_from is not None and b_until < a_from

    ``valid_until`` is the INCLUSIVE last-valid date, so the comparison is strict
    ``<``: A ending 2026-03-31 and B starting 2026-04-01 → ``03-31 < 04-01`` →
    disjoint; A ending 2026-04-01 and B starting 2026-04-01 → they share that
    day → NOT disjoint.

    Each bound is parsed with the fail-open :func:`parse_valid_from` /
    :func:`parse_valid_until`: a missing OR malformed value coerces to ``None``
    (an open bound). Open bounds overlap by default, so a claim with no window —
    or a malformed one — is never disjoint from anything (detection proceeds).
    This is the fail-open posture the contradiction detector needs; no separate
    malformed handling is added here because ``parse_*`` already does it.
    """
    a_from = parse_valid_from(meta_a)
    a_until = parse_valid_until(meta_a)
    b_from = parse_valid_from(meta_b)
    b_until = parse_valid_until(meta_b)
    if a_until is not None and b_from is not None and a_until < b_from:
        return True
    if b_until is not None and a_from is not None and b_until < a_from:
        return True
    return False


# --- Decay bucket (issue athenaeum#904) ---
#
# ``bucket:`` is an optional frontmatter classification declaring how a memory
# DECAYS over time: ``daily`` (rapidly-overwritten status — the latest value
# matters, not the history of prior values), ``weekly``, or ``durable``
# (long-lived; the athenaeum#308 default posture — never auto-swept). It sits
# BESIDE ``valid_from``/``valid_until`` (this file, above) rather than
# replacing them: ``bucket`` says HOW a memory decays; ``valid_from``/
# ``valid_until`` say over WHAT WINDOW a specific claim is true. A daily-bucket
# page with no ``valid_until`` is not yet expired (the athenaeum#308 fail-open
# posture is unchanged) — currency ranking (``recall_service._is_deprioritized_
# for_currency``) and the deterministic sweep (``athenaeum.decay_sweep``) both key
# on the EXISTING ``valid_until_expired`` predicate above, not a new one.
#
# Closed enum, unlike ``source_type``/``memory_class``/etc: those are
# read-side, fail-open axes with an established legacy corpus that must never
# crash the nightly compile on a stale value. ``bucket`` has no legacy corpus
# (this is its first release) and the athenaeum#904 design brief is explicit that an
# invalid value must be REJECTED at the boundary, not silently coerced — so
# :func:`coerce_bucket` (write-time) raises, while :func:`parse_bucket`
# (read-time, for a value already on disk — e.g. a hand-edited page) stays
# fail-open like every other reader in this module.
MEMORY_BUCKETS: frozenset[str] = frozenset({"daily", "weekly", "durable"})


#: Durability ORDER over :data:`MEMORY_BUCKETS`, least to
#: most durable. Used ONLY to fold several memories or pages down to one page-level
#: bucket; it is not a validity concept.
#:
#: ``daily`` < ``weekly`` < ``durable`` is the ordering the bucket names
#: already imply, and most-durable-wins is the only safe direction: the fold
#: decides how long the COMPILED page lives, so a single transient member
#: must not be able to put an expiry on a cluster that also holds a durable
#: claim (the pre-athenaeum#1840 first-non-empty-member-wins fold could, purely
#: as an artifact of cluster-row member order). The converse direction is
#: harmless — an over-long horizon only means the sweep looks at the page
#: later, whereas an over-short one deletes a durable fact.
BUCKET_DURABILITY: dict[str, int] = {"daily": 1, "weekly": 2, "durable": 3}


def coerce_bucket(value: object) -> str:
    """Validate a ``bucket:`` value against :data:`MEMORY_BUCKETS` — a WRITE-time
    boundary function, not a fail-open reader (issue athenaeum#904).

    Every write-time entry point that lets a caller declare a bucket
    (``remember.remember_write``, a shape-rule-emitted correction record in
    ``corrections.process_correction_record``) calls this so an invalid value
    is rejected right there rather than silently persisted. ``None`` / ``""``
    (unset) returns ``""`` — unset is a valid, ordinary state that must behave
    exactly as it did before this field existed. Anything else must be an
    exact member of :data:`MEMORY_BUCKETS` or this raises ``ValueError``.
    """
    if value is None or value == "":
        return ""
    if isinstance(value, str) and value in MEMORY_BUCKETS:
        return value
    raise ValueError(
        f"invalid bucket {value!r}; expected one of {sorted(MEMORY_BUCKETS)}, or unset"
    )


def parse_bucket(meta: Mapping[str, object] | None) -> str:
    """Return the frontmatter ``bucket:`` value, or ``""`` when absent/invalid.

    Read-side companion to :func:`coerce_bucket`: fail-open (the same posture
    every other reader in this module takes) so a corrupted or hand-edited
    on-disk value degrades to "no bucket" rather than raising and breaking
    discovery/compile/recall/the sweep. Rejection happens once, at write time.
    """
    if not meta:
        return ""
    raw = meta.get("bucket")
    if raw is None:
        return ""
    if isinstance(raw, str) and raw in MEMORY_BUCKETS:
        return raw
    log.debug("parse_bucket: invalid bucket %r; treating as absent", raw)
    return ""


# --- Audience / access scoping (issue athenaeum#312) ---
#
# Read-scoping for secondary agents/routines. The audience model is
# RBAC-compatible: ``audience:`` is a free-form list of opaque role/group
# identifiers the operator aligns with an external directory (AD group, app
# role, routine name). The pre-existing schema-validated ``access:`` field
# (open/internal/confidential/personal) is reused as the COARSE visibility
# default and composes with ``audience:``.
#
# Every helper here is FAIL-CLOSED: malformed / unparseable input yields the
# most restrictive interpretation (audience-∅, i.e. owner-only), never
# "public". These helpers only describe a page's tags (they are used by the
# search-index serializer and the ``athenaeum access migrate`` tool); the
# per-page read filter they once fed was removed — reads are decided by the
# ``access:`` policy (docs/guides/access-migration.md).

# The ``access:`` level that maps to "world-readable by every audience".
_ACCESS_PUBLIC = "open"

# Internal sentinel token that marks a page public in the serialized index
# audience string. It is DELIBERATELY distinct from the ``open`` access word so
# "public" is decided ONLY by ``access == open`` at serialization time, never
# by an ``audience:`` role literally named ``open``. ``parse_audience`` also
# refuses this token (and the access-level words) as role ids, so no role can
# ever produce this marker — closing the collision at the source. Exported so
# the backends test the same marker instead of hardcoding a literal.
AUDIENCE_PUBLIC_TOKEN = "__access_open__"

# The ``access:`` levels, ordered least -> most restrictive: the ONE definition
# (athenaeum#3159). ``librarian.FALLBACK_ACCESS``, ``sensitivity_lint``'s
# restricted set and ``_OWNER_ONLY_LEVELS`` are computed from it.
# ``screening._ACCESS_RANK`` keeps a literal copy (screening must import nothing
# from the package at module scope) that a test binds to this tuple.
ACCESS_LEVELS: tuple[str, ...] = (_ACCESS_PUBLIC, "internal", "confidential", "personal")

# The ``access:`` levels that are owner-only: they contribute no audience role
# (see :func:`effective_audience`).
_OWNER_ONLY_LEVELS: frozenset[str] = frozenset(ACCESS_LEVELS) - {_ACCESS_PUBLIC}

# Words that are access levels / the internal public sentinel, NOT audience
# roles. Dropped from any ``audience:`` list so a mislabeled entry can never be
# read as a role grant (and can never forge the public marker).
_RESERVED_AUDIENCE_ROLES: frozenset[str] = frozenset(
    {_ACCESS_PUBLIC, AUDIENCE_PUBLIC_TOKEN} | _OWNER_ONLY_LEVELS
)


def parse_access(meta: dict[str, object] | None) -> str:
    """Return the normalized ``access:`` level, or ``""`` when absent/malformed.

    Case-folded and whitespace-trimmed. A non-string value (a typo'd list or
    mapping) returns ``""`` — which, being neither ``open`` nor a granting
    ``audience:``, fails closed to owner-only for a restricted caller.
    """
    if not meta:
        return ""
    raw = meta.get("access")
    if not isinstance(raw, str):
        return ""
    return raw.strip().lower()


def parse_audience(meta: dict[str, object] | None) -> list[str]:
    """Coerce a frontmatter ``audience:`` value into a clean list of role ids.

    The single normalization point for the read-scoping control (issue athenaeum#312),
    sibling to :func:`parse_refines`/:func:`parse_supersedes`. Accepts:

    - ``None`` / missing key → ``[]`` (no explicit grant).
    - ``list[str]`` of non-empty role/group identifiers → case-folded,
      whitespace-trimmed list.

    Unlike :func:`parse_refines`, this **degrades to withhold rather than
    raise** on malformed input: a scalar ``audience:`` value, a list holding a
    non-string / empty entry, or any other bad shape returns ``[]`` (audience-∅
    → withheld from a restricted caller). This is the fail-closed posture the
    security boundary requires — one bad page must not crash a scheduled recall,
    and a malformed tag must never be read as "public". A debug breadcrumb is
    logged so the operator can find the offending page.

    Reserved words — the access-level names (``open`` / ``internal`` /
    ``confidential`` / ``personal``) and the internal public sentinel — are NOT
    valid role ids and are dropped: ``audience: [open]`` grants no role (public
    is decided only by ``access: open``), so it cannot be mistaken for a
    world-readable grant or forge the index's public marker.
    """
    if not meta:
        return []
    raw = meta.get("audience")
    if raw is None:
        return []
    if not isinstance(raw, list):
        log.debug(
            "audience must be a list of role ids, got %s; withholding",
            type(raw).__name__,
        )
        return []
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            log.debug(
                "audience entries must be non-empty strings, got %r; withholding", entry
            )
            return []
        role = entry.strip().lower()
        if role in _RESERVED_AUDIENCE_ROLES:
            log.debug(
                "audience role %r is a reserved access-level word, not a role; "
                "dropping",
                role,
            )
            continue
        out.append(role)
    return out


def effective_audience(meta: dict[str, object] | None) -> tuple[set[str], bool]:
    """Return ``(granted_roles, is_public)`` for a page's frontmatter.

    - ``is_public`` is True iff ``access: open`` (world-readable).
    - ``granted_roles`` is the set of explicit ``audience:`` role ids. The
      coarse ``access:`` levels in ``_OWNER_ONLY_LEVELS``
      (``internal``/``confidential``/``personal``) contribute NO roles
      (owner-only) unless an explicit ``audience:`` grant is present — the
      composition rule from the design.

    A page with neither ``access: open`` nor an ``audience:`` grant has
    ``(set(), False)`` — audience-∅, withheld from every restricted caller.
    """
    public = parse_access(meta) == _ACCESS_PUBLIC
    roles = set(parse_audience(meta))
    return roles, public


def delimited_index_string(values: Iterable[str]) -> str:
    """Serialize a set/list of tokens as a ``|``-delimited, anchored string.

    Issue athenaeum#964 (AC amendment 2): the ONE shared list-valued-field encoding
    every search backend materializes through, factored out of
    :func:`audience_index_string` (its original, sole caller) rather than each
    caller inventing its own delimiter convention. Anchored on both ends so a
    substring/``LIKE`` test can never cross a token boundary (``|ops|`` never
    matches ``|opsadmin|``) — the same property :func:`audience_index_string`
    already relied on. Empty input returns ``"|"`` (the empty-sentinel shape),
    not ``""``, so a caller can always safely wrap a probe token in ``|...|``.
    """
    parts = sorted({v for v in values if v})
    if not parts:
        return "|"
    return "|" + "|".join(parts) + "|"


def audience_index_string(meta: dict[str, object] | None) -> str:
    """Serialize a page's effective audience for storage in the search index.

    Returns a delimiter-anchored string so a substring/``LIKE`` test can never
    cross a role boundary (``|ops|`` never matches ``|opsadmin|``):

    - public page → ``"|__access_open__|"`` (may also include granted roles).
      The public marker is the internal sentinel, never the ``open`` word, so a
      role can't forge it.
    - roles ``{a, b}`` → ``"|a|b|"`` (sorted for deterministic rebuilds).
    - audience-∅ → ``"|"`` (empty sentinel).

    Stored UNINDEXED in FTS5 (out of the BM25 term space) and as chromadb
    metadata so Layer B can filter INSIDE each backend query.
    """
    roles, public = effective_audience(meta)
    parts: list[str] = [AUDIENCE_PUBLIC_TOKEN] if public else []
    return delimited_index_string(parts + sorted(roles))


def parse_audience_index_string(audience_str: str) -> tuple[list[str], bool]:
    """Inverse of :func:`audience_index_string`: recover ``(roles, is_public)``
    from an already-serialized, delimiter-anchored audience string.

    For a caller that only has the INDEX's stored representation — no
    frontmatter dict to re-derive it from (issue athenaeum#1362's sidecar
    push-telemetry path: ``athenaeum.context``'s FTS5 candidates carry this
    string, not the page's frontmatter). Named here, alongside the forward
    direction, rather than hand-rolled per caller — the sidecar-adapter
    contract (``docs/extending/sidecar-adapter-contract.md`` §2.4) calls out exactly
    this gap: "No inverse-parsing helper for ``audience``'s delimited-string
    form exists... an adapter or downstream consumer that needs the parsed
    role list back out should add that inverse function to
    ``athenaeum.models`` rather than hand-rolling a second parser."

    - ``"|"`` (or empty) → ``([], False)`` — audience-∅.
    - ``"|__access_open__|"`` → ``([], True)``.
    - ``"|a|b|"`` → ``(["a", "b"], False)``.
    - ``"|__access_open__|a|b|"`` → ``(["a", "b"], True)`` — a page can be
      both public AND carry explicit role grants; the public sentinel and
      role tokens are independent.

    Roles are returned already sorted: :func:`delimited_index_string`
    (`audience_index_string`'s own serializer) always emits its tokens
    ``sorted({v for v in values if v})``, so splitting on ``|`` and
    dropping the public sentinel reproduces that order without a second
    sort.
    """
    trimmed = audience_str.strip("|") if audience_str else ""
    if not trimmed:
        return [], False
    tokens = [t for t in trimmed.split("|") if t]
    is_public = AUDIENCE_PUBLIC_TOKEN in tokens
    roles = [t for t in tokens if t != AUDIENCE_PUBLIC_TOKEN]
    return roles, is_public


def render_frontmatter(meta: dict[str, object]) -> str:
    """Render a dict as a YAML frontmatter block.

    Contract: key order preserved (``sort_keys=False``) for tier0
    byte-for-byte round-trip. Do not change without updating
    ``test_render_frontmatter_preserves_key_order``.
    """
    dumped = yaml.dump(
        meta, default_flow_style=False, sort_keys=False, allow_unicode=True
    )
    return f"---\n{dumped}---\n"


# --- Data classes ---


class RawFileTooLargeError(Exception):
    """Raised by :attr:`RawFile.content` when the file exceeds its per-file
    byte bound (issue athenaeum#898).

    Checked via ``stat()`` BEFORE any bytes are read into memory, so a
    pathological multi-megabyte artifact costs one syscall to reject, not a
    full read plus however many LLM calls it would otherwise have driven —
    the concrete failure this bound exists to prevent (one 9.7MB dry-run
    artifact accounted for 93% of timed entity-phase LLM calls for roughly
    three months before it was retired). ``size``/``limit`` are both in
    bytes.
    """

    def __init__(self, ref: str, size: int, limit: int) -> None:
        self.ref = ref
        self.size = size
        self.limit = limit
        super().__init__(
            f"{ref}: {size:,} bytes exceeds the {limit:,}-byte per-file limit"
        )


class RawFileOverBudgetError(Exception):
    """Raised by :func:`athenaeum.tiers.tier3_derive_actions` when a raw
    file's LLM-call count or wall-clock spend crosses its per-file bound
    (issue athenaeum#898, revised athenaeum#994).

    Checked INCREMENTALLY, after each entity action in the file's action
    list completes — not once, post-hoc, after the whole file's actions have
    all run. This is what makes the bound pre-emptive rather than post-hoc:
    a file whose Nth action pushes it over the bound never starts action
    N+1, so the file's *remaining* LLM spend is the one thing actually
    prevented (the pre-athenaeum#994 shape checked once at the end, so a file
    already destined to trip the bound still paid for every one of its
    actions before the check ever ran).

    ``new_entities`` / ``pending_updates`` / ``updated_uids`` / ``escalations``
    (athenaeum#994) carry every action that completed BEFORE the bound
    tripped, in exactly the shape :func:`athenaeum.tiers.tier3_derive_actions`
    itself returns them on a clean run. The catching caller
    (:func:`athenaeum.compile_file.process_one`) writes these to disk — durable
    partial progress — before propagating the error, rather than discarding
    them. This supersedes the athenaeum#898-era contract (preserved verbatim
    in git history) under which NOTHING from an over-bound file was ever
    written; that all-or-nothing shape is what caused the same file to be
    redone in full, at full LLM cost, on consecutive nights (the athenaeum#994
    diagnosis). The un-started remainder of the file's actions is still
    discarded — only actions that had ALREADY completed land — and the raw
    file itself is left on disk exactly as before, so the entity loop's
    existing quarantine/backoff ledger (unchanged by athenaeum#994) still
    accumulates a consecutive-violation count and eventually quarantines a
    file that keeps tripping the bound, rather than reprocessing its
    unstarted remainder identically forever. ``bound`` is ``"llm_calls"`` or
    ``"wall_clock"``.
    """

    def __init__(
        self,
        ref: str,
        *,
        bound: str,
        detail: str,
        new_entities: list[WikiEntity] | None = None,
        pending_updates: list[tuple[Path, str]] | None = None,
        updated_uids: list[str] | None = None,
        escalations: list[EscalationItem] | None = None,
        used: float | None = None,
        limit: float | None = None,
    ) -> None:
        self.ref = ref
        self.bound = bound
        self.detail = detail
        # Issue athenaeum#2075: the measured value and the bound it failed,
        # as numbers, so the quarantine attempt history can state "46 calls
        # vs 24 allowed" without parsing ``detail``.
        self.used = used
        self.limit = limit
        # Issue athenaeum#994: partial durable progress — everything derived
        # (LLM calls already made) before the bound tripped, not yet
        # written by tier3_derive_actions itself (it never writes) but
        # ready for the caller to write verbatim.
        self.new_entities: list[WikiEntity] = new_entities if new_entities is not None else []
        self.pending_updates: list[tuple[Path, str]] = (
            pending_updates if pending_updates is not None else []
        )
        self.updated_uids: list[str] = updated_uids if updated_uids is not None else []
        self.escalations: list[EscalationItem] = (
            escalations if escalations is not None else []
        )
        super().__init__(f"{ref}: over its {bound} bound — {detail}")


@dataclass
class RawFile:
    """A raw intake file from raw/{source}/{timestamp}-{uuid8}.md."""

    path: Path
    source: str
    timestamp: str
    uuid8: str
    _content: str | None = field(default=None, repr=False)
    #: Where this file's bytes are read from (athenaeum#3486). Required, with no
    #: default: a ``RawFile`` built without one is a ``TypeError``.
    reader: ContentReader = field(kw_only=True, repr=False, compare=False)
    # Issue athenaeum#898: per-file byte bound, enforced by `content` below.
    # `None` (the default) preserves pre-athenaeum#898 behaviour verbatim —
    # unbounded reads — for every caller that constructs a `RawFile` directly
    # (most of the test suite, and any future in-process caller) rather than
    # through `athenaeum.intake.discover_raw_files`, which is the one place
    # that resolves and sets this from `librarian.raw_file_max_bytes`
    # (:func:`athenaeum.intake_settings.resolve_raw_file_max_bytes`).
    max_content_bytes: int | None = None
    #: Hash of the bytes as first read. Compiling rewrites ``_content``, never this.
    _read_hash: str | None = field(default=None, repr=False, compare=False)
    #: What this note may join (athenaeum#4490,
    #: :class:`athenaeum.stricter_note.NoteGuard`), set when the note is read.
    note_guard: Any = field(default=None, repr=False, compare=False)
    #: What earlier runs did with this note (athenaeum#4562,
    #: :class:`athenaeum.note_progress.NoteProgress`), set when its work is applied.
    progress: Any = field(default=None, repr=False, compare=False)
    #: Whether the page of every address this note names is marked ``do_not_email``, set when
    #: the note asks not to email somebody and its writer may know whose they are.
    all_marked: bool = field(default=False, repr=False, compare=False)
    #: Whether such a request names somebody else than the person of the one address in the
    #: note (athenaeum#4589), set by the step that would mark a page.
    names_another: bool = field(default=False, repr=False, compare=False)
    #: The page with that address as its name or alias, as a question says it, or ``""``.
    address_page: str = field(default="", repr=False, compare=False)
    #: Why nobody is asked about such a request, for the drop ledger; ``""``: no such case.
    not_asked: str = field(default="", repr=False, compare=False)

    @property
    def content(self) -> str:
        if self._content is None:
            limit = self.max_content_bytes
            if limit is not None:
                # Refuse on the size before any read (athenaeum#898, athenaeum#3482); an
                # unreadable or vanished file raises its own OSError here.
                size = self.reader.size(self.path)
                if size > limit:
                    raise RawFileTooLargeError(self.ref, size, limit)
                # A file that grew since the size check is still never read whole.
                data = self.reader.read(self.path, limit + 1)
                if len(data) > limit:
                    raise RawFileTooLargeError(self.ref, len(data), limit)
            else:
                data = self.reader.read(self.path)
            if self._read_hash is None:
                self._read_hash = hashlib.sha256(data).hexdigest()
            self._content = unhidden(decode_text(data))
        return self._content

    @property
    def read_hash(self) -> str | None:
        """SHA-256 of the bytes this file was compiled from; ``None`` when it was not read."""
        return self._read_hash

    def changed_on_disk(self) -> bool:
        """Whether the file holds other bytes now than when it was first read.

        Compiling takes a model call or more, and a note can be added to meanwhile.
        """
        if self._read_hash is None:
            return False
        try:
            return hashlib.sha256(self.reader.read(self.path)).hexdigest() != self._read_hash
        except FileNotFoundError:
            return False

    @property
    def ref(self) -> str:
        """Short reference for footnotes."""
        return f"{self.source}/{self.path.name}"


@dataclass
class AutoMemoryFile:
    """A raw intake file from ``raw/auto-memory/<scope>/<prefix>_<slug>.md``.

    Parallel sibling to :class:`RawFile` — auto-memory uses a different
    naming convention (``feedback_*.md``, ``project_*.md``, ``reference_*.md``,
    ``user_*.md``, ``Recall_*.md``) and a different frontmatter schema
    (``type`` / ``originSessionId`` / ``originTurn`` / ``sources`` instead
    of the entity schema's ``uid`` / ``name``).

    ``origin_scope`` is the scope directory name verbatim — the full
    path-hash identifier (e.g. ``-Users-alice-Code-projectx``) or
    the literal ``_unscoped``. Preserving this on the record is C2/C3's
    routing key; the compile step downstream will carry it through to the
    wiki entry metadata.
    """

    path: Path
    origin_scope: str
    memory_type: str  # feedback|project|reference|user|recall
    name: str = ""
    description: str = ""
    origin_session_id: str | None = None
    origin_turn: int | None = None
    sources: list[str] = field(default_factory=list)
    # Lane 1 / athenaeum#167: declared relationships to other memories. Both
    # default to empty list. ``refines`` lists ``name:`` slugs of
    # memories this one narrows (general + exception — BOTH stay
    # active). ``supersedes`` lists ``{name, as_of, reason}`` records
    # declaring this memory replaces another (the superseded memory
    # stays for audit but is no longer active guidance). Matching is
    # by ``name:`` slug, not path.
    refines: list[str] = field(default_factory=list)
    supersedes: list[dict[str, str]] = field(default_factory=list)
    # Issue athenaeum#715: honest, non-directional counterpart to ``refines``.
    # Lists ``name:`` slugs of memories a human REJECTED a merge proposal
    # against (this memory is NOT the same claim as those). Written by
    # ``merge_resolution.resolve_merge`` on a ``reject`` decision instead of
    # fabricating a ``refines:`` declaration. Matching is by ``name:`` slug,
    # same as ``refines``/``supersedes``.
    merge_rejected_with: list[str] = field(default_factory=list)
    # Issue athenaeum#191: non-destructive inactive markers written by the resolver's
    # keep_a/keep_b (superseded_by = winner name) and deprecate_both
    # (deprecated = True) enactment. An inactive member is preserved on disk
    # for audit but excluded from recall + the C3 compile so it does not
    # resurface as a live claim.
    superseded_by: str = ""
    deprecated: bool = False
    # Issue athenaeum#260 (slice A of athenaeum#259): origin-traced provenance. ``source_type``
    # is one of :data:`SOURCE_TYPES` (default ``inferred`` so memories written
    # before the citation policy still parse). ``source_ref`` is the ULTIMATE
    # reference — session-id+turn, URL, or document path — NEVER this file's
    # own ``raw/auto-memory/...`` name. Empty when unestablished.
    source_type: str = DEFAULT_SOURCE_TYPE
    source_ref: str = ""
    # Issue athenaeum#326: channel-split provenance annotations. All three are
    # optional and empty by default so legacy auto-memory files round-trip
    # unchanged. ``model`` is the model-id for AI-attributed claims
    # (``agent-observed`` / ``inferred`` / ``model-prior``). ``on_behalf_of``
    # is the responsible human principal (W3C PROV
    # ``actedOnBehalfOf`` — model asserted, human accountable).
    # ``asserter`` is the IdP-compatible identity block for the human
    # who made a ``user-stated`` claim (or ``{}`` when absent). Identity
    # keys on (``iss``, ``sub``) via :func:`asserter_identity_key`.
    model: str = ""
    on_behalf_of: str = ""
    asserter: dict[str, object] = field(default_factory=dict)
    # Issue athenaeum#327: epistemic claim kind, classified once at intake by a cheap
    # LLM pass (:mod:`athenaeum.claim_kind`). One of :data:`CLAIM_KINDS` or ""
    # (unclassified). Routes the resolver's opinion-attribution short-circuit:
    # an ``opinion`` pair keeps BOTH sides with explicit attribution rather
    # than being resolved by source precedence. Empty by default so legacy /
    # unclassified members round-trip unchanged and keep pre-athenaeum#327 behavior.
    claim_kind: str = ""
    # Issue athenaeum#308 (slice 1): claim-level temporal validity. Both are the RAW
    # frontmatter string form (``YYYY-MM-DD`` or "" when absent) so the
    # dataclass predicate re-parses to the SAME date as the dict predicate
    # sees — keeping :meth:`is_inactive` in lockstep with
    # :func:`is_inactive_memory`. ``valid_until`` is the last date the claim was
    # valid (inclusive); absent => open interval (still valid).
    valid_from: str = ""
    valid_until: str = ""
    # Issue athenaeum#904: optional decay classification — one of
    # :data:`MEMORY_BUCKETS`, or ``""`` (unset, behaves exactly as before this
    # field existed). Read via :func:`parse_bucket` (fail-open), never
    # :func:`coerce_bucket` (that is the write-time boundary, not a discovery
    # read).
    bucket: str = ""
    _content: str | None = field(default=None, repr=False)
    #: Where this file's bytes are read from (athenaeum#3486). Required, with no
    #: default: an ``AutoMemoryFile`` built without one is a ``TypeError``.
    reader: ContentReader = field(kw_only=True, repr=False, compare=False)

    @property
    def content(self) -> str:
        if self._content is None:
            self._content = decode_text(self.reader.read(self.path))
        return self._content

    @property
    def ref(self) -> str:
        """Short reference for footnotes — scope/filename."""
        return f"{self.origin_scope}/{self.path.name}"

    def is_inactive(self, as_of: date | None = None) -> bool:
        """True when this member is inactive (athenaeum#191 marker OR expired
        athenaeum#308 validity).

        Mirrors :func:`is_inactive_memory` on the dataclass path (C3 compile):
        inactive iff a ``superseded_by`` pointer or ``deprecated`` flag is set,
        OR ``valid_until`` is in the past relative to ``as_of`` (default today).
        Delegates the temporal check to the shared :func:`valid_until_expired`
        helper — fed the raw ``valid_until`` string — so the two predicates
        cannot drift. An absent/malformed ``valid_until`` is an open interval
        (fail-open, stays active). The lower bound (``valid_from``) is
        intentionally not gated — see :func:`is_inactive_memory`.
        """
        if self.superseded_by or self.deprecated:
            return True
        return valid_until_expired({"valid_until": self.valid_until}, as_of)

    def supersedes_names(self) -> list[str]:
        """Return just the ``name`` keys from :attr:`supersedes` records."""
        out: list[str] = []
        for rec in self.supersedes:
            if isinstance(rec, dict):
                n = rec.get("name")
                if isinstance(n, str) and n:
                    out.append(n)
        return out


def _recorded_time_now() -> datetime:
    """Return the current instant for ``WikiEntity.recorded_at`` stamping.

    Issue athenaeum#1064: isolated to this one seam (rather than inlining
    ``datetime.now(timezone.utc)`` at the call site below) so a test that
    constructs entities across two passes needing the SAME ``recorded_at``
    (e.g. the batch/sync equivalence tests in ``test_batch_mode.py``) can
    freeze it via ``monkeypatch.setattr(models, "_recorded_time_now", ...)``
    instead of racing the real wall clock across a second boundary. Mirrors
    :func:`athenaeum.dimensions.stamp_recorded_time`'s injectable-``now``
    contract without importing it — see the cycle note in
    ``WikiEntity.__post_init__`` below for why that import is not taken.
    """
    return datetime.now(timezone.utc)


@dataclass
class WikiEntity:
    """An entity page in wiki/ using the full entity template format."""

    uid: str
    type: str
    name: str
    aliases: list[str] = field(default_factory=list)
    access: str = "internal"
    tags: list[str] = field(default_factory=list)
    related: list[dict[str, str]] = field(default_factory=list)
    created: str = ""
    updated: str = ""
    body: str = ""
    # Per-claim provenance (issue athenaeum#90 / athenaeum#95). Optional so old wikis
    # without provenance still round-trip cleanly. ``source`` is the
    # wiki-level default; ``field_sources`` overrides per field.
    source: str | dict | None = None
    # ``field_sources`` per-field value is ``str``/``dict`` (legacy)
    # OR ``list[dict]`` of ``{"value", "source"}`` records (per-value
    # attribution for list fields, issue athenaeum#102).
    field_sources: dict[str, str | dict | list] | None = None
    # Issue athenaeum#260: origin-traced provenance threaded onto the entity. Both
    # optional so legacy entities round-trip unchanged. ``source_type`` is one
    # of :data:`SOURCE_TYPES`; ``source_ref`` is the ultimate reference and is
    # never the raw ``auto-memory/...`` filename. Rendered into frontmatter
    # only when set.
    source_type: str | None = None
    source_ref: str | None = None
    # Issue athenaeum#326: channel-split provenance annotations. All three are
    # optional and rendered into frontmatter only when set — legacy
    # entities without them round-trip byte-for-byte unchanged. See the
    # matching fields on :class:`AutoMemoryFile` for semantics.
    model: str | None = None
    on_behalf_of: str | None = None
    asserter: dict[str, object] | None = None
    # Issue athenaeum#996: the memory-taxonomy axis (athenaeum#424) reaches the WRITE
    # model. It existed only on the read/validation model (``schemas.WikiBase``)
    # until now, so no code path could emit it and coverage could only ever be
    # zero — a backfill without this field would decay at the new-page rate.
    # Left ``None`` by a caller it is DERIVED from ``type`` in ``__post_init__``
    # via the adopted rule map, so every newly created page lands classed
    # without any call site having to know the taxonomy. An explicit value
    # always wins; an unmapped ``type`` stays ``None`` and renders no key.
    memory_class: str | None = None
    # Issue athenaeum#1324: one-line summary for the recall hook's injection
    # ("what is this and why does it matter"). Set by the Tier-3 create path
    # from the writer's leading ``Description:`` line, or derived from the
    # opening paragraph when the writer omits it; ``None`` renders no key.
    description: str | None = None
    # Issue athenaeum#714 (dimension registry): four NEW write-side coordinate
    # fields, none of which collide with any existing frontmatter key (see
    # ``athenaeum/dimensions.py``'s module docstring for the collision
    # analysis that ruled out reusing the existing ``scope:`` key — and for
    # why this field is ``provenance_scope``, NOT ``origin_scope``: that
    # identifier is already taken, with an entirely different meaning, by
    # :class:`AutoMemoryFile`'s ``origin_scope`` field above (the raw-intake
    # scope-directory identifier, issue athenaeum#167 — NEVER stored in
    # frontmatter per ``resolutions.py``'s documented invariant). Reusing it
    # here would silently contradict that invariant for readers grepping the
    # name.
    # ``recorded_at`` is stamped unconditionally by ``__post_init__`` below
    # (never writer-supplied); the other three are left exactly as the
    # caller set them — a missing coordinate is not an error, it lands per
    # the dimension's null semantics.
    recorded_at: str | None = None
    # PROVENANCE (where/what context wrote this claim) — never auto-copied
    # into ``claimed_scope`` below. See ``dimensions.py``'s write-discipline
    # section and ``tests/test_dimensions.py::test_provenance_scope_never_populates_claimed_scope``.
    provenance_scope: str | None = None
    # The ASSERTED "scope" kernel-dimension coordinate (where the claim
    # APPLIES) — must be explicit (writer, classifier proposal, or queue
    # answer); never derived from ``provenance_scope``.
    claimed_scope: str | None = None
    # The "subject" kernel-dimension coordinate (identity kind).
    subject: str | None = None
    # Not frontmatter: a write-path choice for a NEW page on a store that opted in
    # to ``opaque_filenames`` (athenaeum#3077). Set by the caller once the
    # destination store is resolved; ``filename`` is then ``<uid>.md`` with no
    # slug of the name. Default ``False`` keeps ``<uid>-<slug>.md``.
    opaque_filename: bool = field(default=False, repr=False, compare=False)
    # A label under a configured ``privacy.labels.key`` other than ``access``, which a new
    # page made from a stricter note gets before its place is chosen (athenaeum#4490).
    page_label: tuple[str, str] | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        # Lazy import: only this one call needs the vocabulary, and
        # ``memory_class`` is a leaf module (see its docstring for why the
        # constants do not live in ``schemas``).
        from athenaeum.memory_class import MEMORY_CLASSES, memory_class_for_type

        if self.memory_class is None or self.memory_class == "":
            self.memory_class = memory_class_for_type(self.type)
        elif self.memory_class not in MEMORY_CLASSES:
            # Warn-and-keep, matching how ``schemas.WikiBase`` treats an
            # unrecognized value (and the athenaeum#93 ``KNOWN_TYPES`` precedent it
            # cites): round-trip fidelity beats silently dropping a value the
            # operator deliberately wrote. The read path warns about it too.
            warnings.warn(
                f"unknown memory_class {self.memory_class!r} "
                f"(recognized: {sorted(MEMORY_CLASSES)})",
                UserWarning,
                stacklevel=2,
            )

        # Issue athenaeum#714: recorded-time kernel dimension — system transaction
        # time, stamped ONCE per construction call where ``recorded_at`` is
        # absent (mirroring ``created``'s own stamp-once-if-absent
        # convention above, NOT ``updated``'s always-refresh one). A caller
        # that reconstructs an already-recorded entity from an on-disk page
        # (an edit/merge round-trip) and threads the existing ``recorded_at``
        # back into the constructor preserves it rather than bumping it —
        # "monotonic per corpus" describes NEW claims entering the corpus,
        # not every subsequent touch of an existing one. The raw-intake path
        # (``intake.tier0_passthrough``) never forwards a raw frontmatter
        # ``recorded_at:`` into this constructor, so a writer cannot get a
        # self-supplied value accepted for a genuinely new page either way —
        # "never writer-supplied" holds because no caller threads untrusted
        # input into this field, not because this method rejects one.
        #
        # Inlined rather than calling ``athenaeum.dimensions.stamp_recorded_time``
        # (which duplicates this one-liner and is the canonical public
        # helper other callers should use): ``models`` is an L1 hub that
        # ``dimensions`` (L1/L2) already imports at module level for the
        # temporal parsers, so a ``models -> dimensions`` back-edge here
        # would close a real import cycle (caught by
        # ``tests/test_import_graph_acyclic.py``'s whole-graph SCC guard,
        # which counts function-local imports too, not just top-level ones).
        if not self.recorded_at:
            self.recorded_at = _recorded_time_now().isoformat(timespec="seconds")

    @property
    def filename(self) -> str:
        if self.opaque_filename:
            return f"{self.uid}.md"
        return f"{self.uid}-{slugify(self.name)}.md"

    def render(self) -> str:
        """Render to full markdown with YAML frontmatter."""
        meta: dict = {
            "uid": self.uid,
            "type": self.type,
            "name": self.name,
        }
        # Issue athenaeum#996: emitted immediately after ``type`` — the two type
        # axes read together (docs/design/memory-taxonomy.md §2). Absent when the
        # rule map does not decide, never defaulted to a class.
        if self.memory_class:
            meta["memory_class"] = self.memory_class
        # Issue athenaeum#1324: one-line summary the recall hook injects next to
        # the page name. Emitted only when set — legacy entities round-trip
        # unchanged; the backfill (``athenaeum description backfill``) fills
        # the gap on existing pages.
        if self.description:
            meta["description"] = self.description
        if self.aliases:
            meta["aliases"] = self.aliases
        meta["access"] = self.access
        if self.tags:
            meta["tags"] = self.tags
        if self.related:
            meta["related"] = self.related
        if self.created:
            meta["created"] = self.created
        if self.updated:
            meta["updated"] = self.updated
        if self.source is not None:
            meta["source"] = self.source
        if self.field_sources:
            meta["field_sources"] = self.field_sources
        if self.source_type is not None:
            meta["source_type"] = self.source_type
        if self.source_ref is not None:
            meta["source_ref"] = self.source_ref
        if self.model is not None:
            meta["model"] = self.model
        if self.on_behalf_of is not None:
            meta["on_behalf_of"] = self.on_behalf_of
        if self.asserter is not None:
            meta["asserter"] = self.asserter
        # Issue athenaeum#714: dimension-registry coordinates. Rendered only when
        # set — legacy entities without them round-trip byte-for-byte
        # unchanged, matching every other optional-field convention above.
        if self.recorded_at is not None:
            meta["recorded_at"] = self.recorded_at
        if self.provenance_scope is not None:
            meta["provenance_scope"] = self.provenance_scope
        if self.claimed_scope is not None:
            meta["claimed_scope"] = self.claimed_scope
        if self.subject is not None:
            meta["subject"] = self.subject
        if self.page_label is not None:
            meta[self.page_label[0]] = self.page_label[1]
        return render_frontmatter(meta) + "\n" + self.body


@dataclass
class ClassifiedEntity:
    """Output of Tier 2 classification."""

    name: str
    entity_type: str
    tags: list[str]
    access: str
    is_new: bool
    existing_uid: str | None = None
    observations: str = ""
    # Issue athenaeum#1866: True when this classification came from a
    # tier-0 person-registry hint candidate the tier-2 classifier affirmed
    # (a ``candidate_uid`` response item), rather than an ordinary
    # freshly-classified entity. Downstream (``compile_file.process_one``'s
    # action-building loop) this both selects the ``EntityAction`` that
    # inherits it (see :attr:`EntityAction.from_person_hint`) and gates the
    # ``raw.content[:2000]`` fallback: a hint-derived item's ``observations``
    # is always the classifier's stated claim, never a whole-file paste.
    from_person_hint: bool = False
    #: Relevance category the Tier-2 classifier assigned (athenaeum#2647): a tag
    #: from the ``tags.md`` vocabulary, possibly hierarchical
    #: (``personal/travel``), or ``None``. Only requested when a relevance
    #: policy names a tag; read by :mod:`athenaeum.relevance_classify`.
    category: str | None = None
    #: Values that were cut from :attr:`name`, because nobody has cleared them (athenaeum#4000).
    cut_from_name: tuple[str, ...] = ()
    #: The uid the page gets, when its name has a mark that is made from it.
    new_uid: str = ""
    #: The classifier's confidence in :attr:`category`: ``"high"``, ``"low"``
    #: or ``None`` (not emitted). Anything but ``"high"`` is *unsure*.
    category_confidence: str | None = None


@dataclass
class EntityAction:
    """A create or update action for Tier 3."""

    kind: Literal["create", "update"]
    name: str
    entity_type: str
    tags: list[str]
    access: str
    existing_uid: str | None
    observations: str
    # Issue athenaeum#1866: True when this action was derived from a tier-0
    # person-registry hint the tier-2 classifier affirmed (see
    # :attr:`ClassifiedEntity.from_person_hint`). ``tiers.tier3_merge_params``
    # reads this to prepend the person-hint subject-mismatch verify note to
    # the merge prompt; ``tiers.tier3_merge`` reads it to drop (never
    # full-echo) an action that needs the full-echo fallback.
    from_person_hint: bool = False
    #: athenaeum#4511: for an update of a person page with a one-word name or alias,
    #: the longer names in the note that have that word: other people, named to the merge.
    others: tuple[str, ...] = ()
    #: Set by a merge that dropped this action though it should have been written.
    unwritten_why: str = ""
    #: See :attr:`ClassifiedEntity.cut_from_name`.
    cut_from_name: tuple[str, ...] = ()
    #: The uid the page gets, when its name has a mark that is made from it.
    new_uid: str = ""


#: Names of new pages that go to a private place, for the note in hand: not for a log.
_NAMES_NOT_LOGGED: ContextVar[frozenset[str]] = ContextVar("names_not_logged", default=frozenset())


def do_not_log(names: Iterable[str], *, only: bool = False) -> None:
    """Keep *names* out of the log lines that name a page being made. With *only* forget the
    names of the note before."""
    known = frozenset() if only else _NAMES_NOT_LOGGED.get()
    _NAMES_NOT_LOGGED.set(known | frozenset(names))


def shown_name(name: str) -> str:
    """*name* as a log line may show it."""
    return "(a private page)" if name in _NAMES_NOT_LOGGED.get() else name


@dataclass
class EscalationItem:
    """An item to escalate to _pending_questions.md."""

    raw_ref: str
    entity_name: str
    conflict_type: str  # "principled" | "ambiguous" | "classification_failed"
    description: str
    # Optional resolver proposal threaded through from
    # :func:`athenaeum.resolutions.propose_resolution`. When present and
    # confidence >= the configured threshold, :func:`tier4_escalate`
    # auto-applies the resolution to the rendered block. Typed as
    # ``Any`` to avoid a circular import (resolutions.py imports
    # AutoMemoryFile from this module). The runtime type is
    # ``athenaeum.resolutions.ResolutionProposal | None``.
    proposal: Any = None
    # Absolute paths of the flagged member files in resolver ``a``/``b``
    # order (``members[0]`` is side ``a``, ``members[1]`` is side ``b``).
    # Populated by :func:`athenaeum.merge._emit_escalation` so the
    # enactment lane (athenaeum#166 follow-up) can DELETE the target member when a
    # high-confidence ``forget_*`` / ``correct_*`` verdict auto-applies.
    # Empty for non-source-attributed escalations (the enactment lane then
    # no-ops). Stored as strings to keep the dataclass trivially copyable.
    # Settled-pair matching reads the members from this list only, never from
    # a ``Members involved:`` line in the description. Nothing in the package
    # fills it today, so matching by member key is unused.
    members: list[str] = field(default_factory=list)
    # Issue athenaeum#1993: the block's ``**Decision kind**:`` tag -- the
    # SAME generic field athenaeum#1290 added to
    # :class:`athenaeum.answers.PendingQuestion` for ``confirmation``, now
    # also written by the DETECTOR side (:func:`tier4_escalate`), not just
    # the agent-raised side (:func:`athenaeum.answers.raise_pending_question`).
    # Defaults to ``"question"`` -- every pre-athenaeum#1993 caller's output
    # is byte-for-byte unchanged (`tier4_escalate` only renders a
    # ``**Decision kind**:`` line when this is NOT the default; see that
    # function). ``"coordinate"`` is the one other value in use today
    # (:func:`athenaeum.verdict_effects.queue_coordinate_batch`).
    decision_kind: str = "question"
    # Issue athenaeum#4194: ``<page id>=<hash>`` for both pages of a comparator
    # direction question, as they read when it was asked.
    pages_as_asked: str = ""
    #: The type of the page a create would have made, when no page exists yet:
    #: :func:`athenaeum.tiers.tier4_escalate` stamps the location that type is kept in.
    page_type: str = ""
    # Issue athenaeum#2519: a durable copy of the conflicting claims and the
    # path of the compiled wiki page they landed in, captured by the raise
    # site at the moment a contradiction question is created. The
    # librarian deletes a raw file (``raw_ref``) on its normal intake-
    # consumption schedule regardless of whether a question is still open
    # against it (unchanged by this issue — see its AC3); a contradiction
    # whose write-back would otherwise depend on that raw file still
    # existing stores this copy so the answer can be applied to the
    # compiled page later, even once the raw file is gone.
    # :func:`athenaeum.tiers.attach_contradiction_writeback_copy` is the
    # sole writer, called once by ``athenaeum.librarian``'s entity-tier
    # loop right after a ``tier3_merge`` escalation for an "update" action.
    # Both default to ``""`` -- every other escalation constructor in this
    # codebase leaves them unset, and :func:`athenaeum.tiers.tier4_escalate`
    # only renders the corresponding block lines when non-empty, so no
    # pre-athenaeum#2519 rendered block changes.
    compiled_page: str = ""
    conflicting_claims: str = ""


# Conflict taxonomy (moved from athenaeum.contradictions, issue athenaeum#1253, step S0 of the
# athenaeum#715 phase-4 plan) -- the categories the wiki/review queue consumers branch on.
# ``factual`` vs ``prescriptive`` are the original two; ``stance`` (issue athenaeum#327)
# routes an EVALUATIVE (opinion) pair to the resolver's opinion-attribution short-circuit
# instead of a precedence winner. "Principled" contradictions from Tier 3 stay in the
# tiers.py escalation path; this taxonomy is auto-memory-specific.
ConflictType = Literal["factual", "prescriptive", "stance"]


@dataclass
class ContradictionResult:
    """Outcome of one cluster's contradiction check.

    Cross-cutting shape (issue athenaeum#1253): originally defined in
    :mod:`athenaeum.contradictions` (the C4 detector), moved here so
    :attr:`MergedWikiEntry.contradiction <athenaeum.merge.MergedWikiEntry.contradiction>`
    and the resolver (:mod:`athenaeum.resolutions`) can reach the type without
    depending on the detector module surviving. Re-exported from
    :mod:`athenaeum.contradictions` for back-compat -- no behaviour change.
    """

    detected: bool
    conflict_type: ConflictType | None = None
    members_involved: list[str] = field(default_factory=list)
    conflicting_passages: list[str] = field(default_factory=list)
    rationale: str = ""
    # Issue athenaeum#569 (H6): True when this verdict is a fail-open degrade caused by
    # the detector call giving up AFTER its transient-error retries (a 429/529/
    # connection blip that outlived `with_retry`), NOT a genuine "no
    # contradiction". merge.py marks such clusters detection-incomplete so the
    # next run's delta set re-examines them regardless of file changes. Defaults
    # False, so a normal not-detected / detected verdict never re-queues.
    incomplete: bool = False


# Per-model rate table (issue athenaeum#247). Maps a model-id PREFIX to its
# (input, output) price in USD per million tokens. Matched by LONGEST
# prefix so dated ids (``claude-haiku-4-5-20251001``) resolve to the
# right family. The SOURCE OF TRUTH for model IDs and pricing is the
# ``claude-api`` skill's model catalog — NOT a training prior (see hestia#1055,
# where four issues were falsely blocked by a recalled catalog). Cross-checked
# against Anthropic public pricing (https://www.anthropic.com/pricing).
# Verified 2026-08-01 for the Claude 5 family additions below.
#
# PERIODIC REVIEW: these are hard-coded Anthropic public list prices. They do
# NOT auto-update — Anthropic price changes (new model families, rate cuts,
# tier changes) require a manual edit HERE, after re-reading the ``claude-api``
# skill. This constant is the single update site for model pricing IN CODE;
# nothing else in the codebase hard-codes per-MTok rates.
#
# Issue athenaeum#783: at RUNTIME this table is no longer consulted directly by
# :func:`_rates_for_model` — it is instead the seed for two things: (1) the
# process-wide default installed into :data:`_ACTIVE_MODEL_RATES_USD_PER_MTOK`
# below (so any caller that never loads ``athenaeum.yaml`` — every existing
# unit test, a library caller instantiating :class:`TokenUsage` directly —
# sees byte-identical pricing to before athenaeum#783), and (2) the ``pricing:``
# section :func:`athenaeum.init.write_default_config` serializes into a
# fresh install's ``athenaeum.yaml`` (via :func:`default_model_rates`) so
# ``athenaeum init`` ships priced correctly out of the box. Editing this dict
# is still the one update site — the yaml a maintainer sees at ``init`` time
# is GENERATED from it, never hand-duplicated.
_MODEL_RATES_USD_PER_MTOK: dict[str, tuple[float, float]] = {
    # Claude 5 family (issue athenaeum#577, precondition B1 of epic athenaeum#516). Recorded
    # BEFORE any DEFAULT_*_MODEL moves to it (athenaeum#580) so a bump can never fall
    # through to the blended fallback and silently under-report spend. Sonnet 5
    # carries an introductory $2/$10 through 2026-08-31, but this table has NO
    # time dimension — a prefix-keyed rate cannot expire — so the STANDARD rate
    # is recorded (Occam decision 2026-07-31): encoding the promo would go
    # silently wrong on 2026-09-01, and standard errs toward over-reporting
    # spend, the safe direction for a financial consumer.
    "claude-opus-5": (5.0, 25.0),
    "claude-sonnet-5": (3.0, 15.0),
    # claude-fable-5 / claude-mythos-5 (issue athenaeum#777): this table and the
    # model-level sampling-capability table (a since-removed declaration-only
    # primitive, uncalled, athenaeum#2437) were not kept in sync while both
    # existed — the latter had listed claude-fable-5 since athenaeum#577, but
    # this one never did, so any run tagged claude-fable-5 or claude-mythos-5 fell
    # through to the blended fallback and under-reported spend 6.67x ($1.50/$7.50
    # blended vs. the real $10.00/$50.00). claude-mythos-5 is Project
    # Glasswing-only but is a real, released model, priced identically to Fable.
    # Recorded BEFORE either can be armed by a DEFAULT_*_MODEL move, for the same
    # reason as the Claude 5 family above.
    "claude-fable-5": (10.0, 50.0),
    "claude-mythos-5": (10.0, 50.0),
    # Jev (TypeSafe AI) typed-decision backend (issue athenaeum#1997). Published
    # rate: $0.042/M input, $0/M output (flaviocopes.com/jev/, re-verify at
    # build time per the issue's own AC — unverified against a live account
    # while implementing this). configure_model_rates() REPLACES this table
    # wholesale from athenaeum.yaml's `pricing:` section when one is set, so a
    # deployment that already carries a `pricing:` section must add this row
    # by hand to its OWN athenaeum.yaml — this code-default entry only helps
    # an install with no `pricing:` override.
    "jev": (0.042, 0.0),
    # Explicit 4.6/4.7/4.8-tier and Sonnet-4.6/Haiku-4.5 entries (issue athenaeum#777).
    # The shorter claude-opus-4 / claude-sonnet-4 / claude-haiku-4 prefixes below
    # already resolve these correctly via longest-prefix match — this is
    # legibility and future-proofing (a reader should not have to trust prefix
    # arithmetic to know these are priced), not a second pricing bug.
    "claude-opus-4-8": (5.0, 25.0),
    "claude-opus-4-7": (5.0, 25.0),
    "claude-opus-4-6": (5.0, 25.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-opus-4": (5.0, 25.0),
    "claude-sonnet-4": (3.0, 15.0),
    "claude-haiku-4": (1.0, 5.0),
}

# Blended fallback rate (USD per million tokens) for tokens accumulated
# WITHOUT a model tag, or tagged with an id that matches no prefix above
# (e.g. routed via a proxy). Matches the historical pre-athenaeum#247 estimate.
# Issue athenaeum#783: this fallback is UNCHANGED and stays reachable for genuinely
# untagged tokens — that is its original purpose (athenaeum#247). What changed is
# the *reachability* for a TAGGED model: :func:`athenaeum.spend_settings.preflight_model_rates`
# (wired into ``athenaeum run``'s precondition gate, mirroring
# :func:`athenaeum.provider.preflight_provider`) resolves every model-knob this
# run will actually use and fails the run at startup if any is unpriced under
# the ACTIVE table below — so a tagged model used by a real run never reaches
# this fallback silently. ``_rates_for_model`` itself is unchanged for a tag
# that was never resolved through a knob (e.g. a proxy-routed id) — see the
# athenaeum#783 issue's "Design decision" for why the preflight, not a change to this
# function, is the mechanism that keeps that promise.
_BLENDED_INPUT_USD_PER_MTOK = 1.50
_BLENDED_OUTPUT_USD_PER_MTOK = 7.50


def default_model_rates() -> dict[str, tuple[float, float]]:
    """Return a COPY of the code-default per-MTok rate table (issue athenaeum#783).

    Two callers: (1) ``athenaeum init``'s default-config generator
    (:func:`athenaeum.init.write_default_config`) serializes this into a
    fresh ``athenaeum.yaml``'s ``pricing:`` section, so a new install is
    priced correctly out of the box from the SAME literal a maintainer edits
    when a vendor price changes — never a hand-copied second list; (2)
    :func:`configure_model_rates`'s fallback when no yaml ``pricing:``
    section is set (pre-athenaeum#783 configs keep today's behavior unchanged
    until they gain one). A copy, not the live dict, so neither caller can
    mutate the module constant.
    """
    return dict(_MODEL_RATES_USD_PER_MTOK)


# The EFFECTIVE / ACTIVE per-MTok rate table :func:`_rates_for_model` and
# :func:`model_has_price` consult (issue athenaeum#783). Starts as the code default
# so any caller that never loads config sees byte-identical pricing to before
# athenaeum#783. A real ``athenaeum run`` REPLACES this wholesale via
# :func:`configure_model_rates`, once :func:`athenaeum.spend_settings.resolve_model_rates`
# has read the operator's ``athenaeum.yaml`` ``pricing:`` section — REPLACE
# semantics, not an overlay/merge with this code table. See the athenaeum#783
# issue's "Design decision" for why a per-prefix merge (yaml overlaying the
# code table, which stays the floor) was rejected: an omission in yaml would
# keep silently reading the code default — the invisible second source of
# truth the athenaeum#783 preflight exists to kill for a model the run actually uses.
_ACTIVE_MODEL_RATES_USD_PER_MTOK: dict[str, tuple[float, float]] = dict(
    _MODEL_RATES_USD_PER_MTOK
)


def configure_model_rates(rates: dict[str, tuple[float, float]] | None) -> None:
    """Install *rates* as the effective per-MTok table for this process (athenaeum#783).

    REPLACES the active table outright — never merges with the code default.
    A non-empty *rates* (validated entries from ``athenaeum.yaml``'s
    ``pricing:`` section, via :func:`athenaeum.spend_settings.resolve_model_rates`)
    becomes the WHOLE table: a prefix the operator's yaml does not mention is
    no longer priced from this call onward, by design — yaml is authoritative,
    not a floor the code table backfills (see the athenaeum#783 issue). ``None`` or
    an empty dict resets to the code default (:func:`default_model_rates`) —
    correct both for a config with no ``pricing:`` section (pre-athenaeum#783
    installs) and for test teardown. This function is unconditional (never a
    no-op on empty input) precisely so a stale table installed by a PRIOR call
    in the same process (a previous run, or an earlier test) can never leak
    into this one.
    """
    global _ACTIVE_MODEL_RATES_USD_PER_MTOK
    _ACTIVE_MODEL_RATES_USD_PER_MTOK = dict(rates) if rates else default_model_rates()


def _lookup_rate(
    model: str, rates: dict[str, tuple[float, float]]
) -> tuple[float, float] | None:
    """Longest-prefix match of *model* against *rates*, or ``None`` (athenaeum#783).

    Shared by :func:`_rates_for_model` (which falls back to the blended rate
    on a miss) and :func:`model_has_price` (the athenaeum#783 preflight's check,
    which must NOT fall back — a miss there is exactly the loud-failure signal
    the preflight exists to raise).
    """
    best: tuple[float, float] | None = None
    best_len = -1
    for prefix, candidate in rates.items():
        if model.startswith(prefix) and len(prefix) > best_len:
            best, best_len = candidate, len(prefix)
    return best


def model_has_price(model: str) -> bool:
    """Return whether *model* resolves to a real rate under the ACTIVE table
    (issue athenaeum#783) — i.e. would NOT fall back to the blended rate.

    Used by the startup preflight (:func:`athenaeum.spend_settings.preflight_model_rates`)
    so a tagged model that would otherwise silently under-report at the
    blended rate instead fails the run loudly before any cost is computed.
    """
    return _lookup_rate(model, _ACTIVE_MODEL_RATES_USD_PER_MTOK) is not None


def _rates_for_model(model: str | None) -> tuple[float, float]:
    """Return ``(input, output)`` USD/MTok for *model* (longest-prefix match).

    Untagged (``None``) or unknown ids fall back to the blended rate. Reads
    the ACTIVE table (issue athenaeum#783's :data:`_ACTIVE_MODEL_RATES_USD_PER_MTOK`,
    replaceable via :func:`configure_model_rates`), not the code-default table
    directly, so a resolved ``athenaeum.yaml`` ``pricing:`` override changes
    cost immediately without threading config through every :class:`TokenUsage`
    call site.
    """
    if model:
        match = _lookup_rate(model, _ACTIVE_MODEL_RATES_USD_PER_MTOK)
        if match is not None:
            return match
    return (_BLENDED_INPUT_USD_PER_MTOK, _BLENDED_OUTPUT_USD_PER_MTOK)


_T = TypeVar("_T")


def _longest_prefix_value(model: str | None, table: dict[str, _T]) -> _T | None:
    """Longest-prefix ``startswith`` match of *model* against *table*, or
    ``None`` if *model* is falsy or matches no recorded prefix.

    Shared scan for the model-capability tables below (sampling-params,
    prompt-caching, adaptive-thinking): each is keyed by model-id prefix and
    wants the value for the LONGEST matching prefix, treating a miss as
    ``None`` rather than a default that could be confused for a recorded
    fact. Factored out so the loop is written once, not once per table.
    """
    if not model:
        return None
    best: _T | None = None
    best_len = -1
    for prefix, value in table.items():
        if model.startswith(prefix) and len(prefix) > best_len:
            best, best_len = value, len(prefix)
    return best


# Model-level prompt-caching capability (issue athenaeum#927). Records the MINIMUM
# cacheable prefix length, in tokens. A ``cache_control`` breakpoint on a prefix
# shorter than this is accepted by the API and then silently ignored — no error,
# no warning, and ``cache_creation_input_tokens`` stays 0 forever. That silence is
# exactly what let athenaeum#790's detector breakpoint ship INERT and go unnoticed
# through two days of metered runs: a 630-token prefix marked cacheable, sent to a
# model whose floor is 4,096.
#
# The threshold is per-model and NOT monotonic across generations — the Claude 5
# tier halved it to 512 while Opus 4.6/4.5 and Haiku 4.5 sit at 4,096 — so it can
# be neither approximated by "newer is lower" nor collapsed to one constant. A
# prompt that caches on Opus 5 silently does not cache on Haiku 4.5.
#
# Verified 2026-08-15 against the ``claude-api`` skill (the source of truth for
# model facts, per hestia#1055); it agrees with the per-model figures already
# recorded in prose at ``resolutions.py``'s athenaeum#230 breakpoint comment.
# Keyed by the same longest-prefix ``startswith`` style as the rate table
# above; maintain the three tables together.
_MIN_CACHEABLE_PREFIX_TOKENS: dict[str, int] = {
    # Claude 5 tier — 512.
    "claude-opus-5": 512,
    "claude-fable-5": 512,
    "claude-mythos-5": 512,
    # 1,024 tier.
    "claude-opus-4-8": 1024,
    "claude-opus-4-1": 1024,
    "claude-opus-4-0": 1024,
    "claude-sonnet-5": 1024,
    "claude-sonnet-4-6": 1024,
    "claude-sonnet-4-5": 1024,
    "claude-sonnet-4-0": 1024,
    # 2,048 tier.
    "claude-opus-4-7": 2048,
    "claude-mythos-preview": 2048,
    "claude-3-5-haiku": 2048,
    # 4,096 tier — note Haiku 4.5 is the HIGHEST floor in the table, not the
    # lowest: the cheapest model is the hardest one to cache a short prefix on.
    "claude-opus-4-6": 4096,
    "claude-opus-4-5": 4096,
    "claude-haiku-4-5": 4096,
    # Family-level fallbacks, mirroring the short prefixes the rate table carries
    # so the two stay total over the same set of ids. Where a family spans more
    # than one floor, the fallback records the HIGHEST (most conservative) of
    # them: an id that only matches the family prefix is one we cannot pin to a
    # generation, and over-stating the floor can only refuse to certify a
    # breakpoint that would have worked, never certify one that is inert.
    # claude-opus-4 spans 1,024 (4.0/4.1/4.8) to 4,096 (4.5/4.6) -> 4,096.
    "claude-opus-4": 4096,
    # claude-sonnet-4 is 1,024 across 4.0/4.5/4.6 -> no ambiguity.
    "claude-sonnet-4": 1024,
    # claude-haiku-4 has exactly one member, Haiku 4.5.
    "claude-haiku-4": 4096,
    # Jev (TypeSafe AI, issue athenaeum#1997) is not an Anthropic Messages API
    # model and never receives a ``cache_control`` breakpoint -- its wire
    # protocol (decision_provider.py) has no such concept at all. Recorded
    # here only because ``test_min_cacheable_table_covers_every_priced_model_
    # family`` requires every ``_MODEL_RATES_USD_PER_MTOK`` prefix to have a
    # floor; the value is inert (no call site ever consults it for "jev").
    # Uses the most conservative tier so it can never be mistaken for a
    # cacheable prefix if that assumption ever changes.
    "jev": 4096,
}


def min_cacheable_prefix_tokens(model: str | None) -> int | None:
    """Minimum cacheable prefix length in tokens for *model* (longest-prefix
    match), or ``None`` if *model* matches no recorded prefix (issue athenaeum#927).

    ``None`` means UNKNOWN, never "no minimum" — a caller deciding whether to set
    a ``cache_control`` breakpoint must treat an unknown model as un-assertable
    rather than assuming the breakpoint will engage. Silence is the whole failure
    mode this table exists to make checkable.
    """
    return _longest_prefix_value(model, _MIN_CACHEABLE_PREFIX_TOKENS)


# Model-level adaptive-thinking capability (issue athenaeum#1336). Records whether
# a model honours ``thinking: {"type": "adaptive"}`` at all. A model recorded
# ``False`` here rejects ``adaptive`` with HTTP 400 and must be sent the older
# ``{"type": "enabled", "budget_tokens": N}`` form instead; the ``write`` knob's
# three call sites (``tier3_create_params`` / ``tier3_merge_params`` /
# ``tier3_merge_full_params`` in ``tiers.py``) requested ``adaptive``
# unconditionally and 400'd on every call the moment that knob pointed at such
# a model — see athenaeum#1262's live eval, which this table exists to make
# checkable ahead of a call instead of after a bill.
#
# Two facts below are non-obvious and safety-relevant, so they are recorded as
# comments, not just data:
#
# 1. On ``claude-fable-5`` / ``claude-fable-5-1`` / ``claude-mythos-5`` /
#    ``claude-mythos-5-1``, ``{"type": "disabled"}`` is REJECTED with a 400 —
#    thinking is always on there. That is the MIRROR IMAGE of this issue's
#    defect, and it is why those four are recorded ``True``: a ``False`` entry
#    would make :func:`athenaeum.provider.resolve_thinking`'s downgrade path
#    emit the one value those models refuse.
# 2. ``claude-haiku-4`` has exactly one member (Haiku 4.5), so
#    ``"claude-haiku-4": False`` is a safe family fallback — mirroring the
#    ``_MIN_CACHEABLE_PREFIX_TOKENS`` family-fallback idiom above.
#    ``claude-opus-4`` and ``claude-sonnet-4`` are NOT safe fallbacks: those
#    families straddle the adaptive-thinking boundary (4.0/4.1/4.5 do not
#    support it, 4.6/4.7/4.8 do), so no family-level entry is recorded for
#    them — an id matching only the bare family prefix stays UNRECORDED
#    (``None``) rather than guessed in either direction.
#
# Verified 2026-09-03 against the ``claude-api`` skill (the source of truth for
# model facts, per hestia#1055). Keyed by the same longest-prefix ``startswith``
# style as the rate table and _MIN_CACHEABLE_PREFIX_TOKENS above; maintain the
# three tables together. An unrecorded id resolves to ``None`` (unchanged
# behaviour), never a guess — this table must not become a gate a
# newly-released model has to be added to before it works.
_ADAPTIVE_THINKING_SUPPORTED_PREFIXES: dict[str, bool] = {
    # Supported — adaptive thinking is the on-mode for these tiers.
    "claude-opus-5": True,
    "claude-opus-4-8": True,
    "claude-opus-4-7": True,
    "claude-opus-4-6": True,
    "claude-sonnet-5": True,
    "claude-sonnet-4-6": True,
    # Fable/Mythos: `disabled` 400s here (fact 1 above) — always-on, so `True`.
    "claude-fable-5": True,
    "claude-fable-5-1": True,
    "claude-mythos-5": True,
    "claude-mythos-5-1": True,
    # NOT supported — these predate adaptive thinking and take the old
    # ``{"type": "enabled", "budget_tokens": N}`` form instead.
    "claude-haiku-4-5": False,
    "claude-sonnet-4-5": False,
    "claude-sonnet-4-0": False,
    "claude-opus-4-5": False,
    "claude-opus-4-1": False,
    "claude-opus-4-0": False,
    "claude-3-5-haiku": False,
    # Family-level fallbacks (fact 2 above). No claude-opus-4 / claude-sonnet-4
    # fallback — those families straddle the boundary.
    "claude-haiku-4": False,
    "claude-haiku-3": False,
}


def adaptive_thinking_supported(model: str | None) -> bool | None:
    """Whether *model* honours ``thinking: {"type": "adaptive"}`` (longest-prefix
    match), or ``None`` if *model* matches no recorded prefix (issue athenaeum#1336).

    ``None`` means UNKNOWN, not "unsupported" — :func:`athenaeum.provider.resolve_thinking`
    treats an unrecorded model as unchanged behaviour (no downgrade), so a
    newly-released model works with no table update required.
    """
    return _longest_prefix_value(model, _ADAPTIVE_THINKING_SUPPORTED_PREFIXES)


#: Characters per token used by :func:`estimate_prompt_tokens`. Deliberately an
#: OVER-estimate of density so dividing by it yields a conservative LOWER bound on
#: the true token count. Calibrated against the two live ``count_tokens``
#: measurements recorded in issue athenaeum#927: ``_RESOLVE_SYSTEM`` is 11,728 chars /
#: 4,395 tokens (2.67 chars/token) and ``_DETECT_SYSTEM`` is 2,344 chars / 630
#: tokens (3.72). Both are denser than 4.0, so chars/4 under-counts both — which
#: is the direction that keeps :func:`estimate_prompt_tokens` honest.
_CHARS_PER_TOKEN_LOWER_BOUND = 4.0


def estimate_prompt_tokens(text: str) -> int:
    """A conservative LOWER bound on the token count of *text* (issue athenaeum#927).

    Exists so the minimum-cacheable-prefix property can be asserted offline, in a
    unit test, with no API key and no network call — the alternative (a live
    ``count_tokens`` request per prompt) is precisely the kind of check that does
    not run in CI and so does not catch the next inert breakpoint.

    Because the result under-counts, ``estimate_prompt_tokens(p) >= minimum``
    proves the real prefix clears *minimum*; the converse does NOT hold, so a
    prompt failing this bound is "not provably cacheable", not "provably
    uncacheable". That asymmetry is deliberate: it can only refuse to certify a
    breakpoint that would in fact have worked, never certify one that is inert.
    """
    return int(len(text) / _CHARS_PER_TOKEN_LOWER_BOUND)


#: The non-batched surfaces ``batch.py``'s module docstring declares out
#: of scope for the Batch API transport (issue athenaeum#1148's citation;
#: this issue, athenaeum#1289, is the instrumentation it asked for). Each
#: string is a value a call site passes as :meth:`TokenUsage.add`/
#: :meth:`~TokenUsage.add_tokens`/:meth:`~TokenUsage.add_batch_tokens`'s
#: ``surface=`` kwarg. "The C4 contradiction detector and resolver" is ONE
#: bullet in the declared list (and therefore one surface tag here) even
#: though the two calls resolve to different ``knob`` values (``classify``
#: vs ``resolve``) — see ``contradictions.detect_contradictions`` and
#: ``resolutions.propose_resolution``'s call sites for the two functions
#: sharing this tag. The two zero-LLM-call surfaces (``tier0_passthrough`` and
#: ``tier1_programmatic_match``) have no ``usage`` accumulation point and never
#: appear as a key in :attr:`TokenUsage.per_surface`; they have no constant here.
SURFACE_C4_CONTRADICTION = "c4_contradiction"
SURFACE_SAME_PAGE_MULTI_MERGE = "same_page_multi_merge"
SURFACE_TIER2_TRUNCATION_RETRY = "tier2_truncation_retry"
SURFACE_TIER3_FULL_ECHO_FALLBACK = "tier3_full_echo_fallback"
#: Not one of the six declared surfaces — the reporting-layer bucket
#: (:func:`athenaeum.spend.tokens_by_surface`) that makes every OTHER call
#: site's spend (batched tier-2/tier-3, and every knob this issue does not
#: attribute — reasoning tiers, topic, rule_proposals, the freetext-edit
#: resolver path, the reresolve heal pass, etc.) visible as a named
#: remainder rather than silently dropped. Never accumulated directly on
#: :attr:`TokenUsage.per_surface` — see that function's docstring.
SURFACE_UNATTRIBUTED = "unattributed"


#: The token counters of one batch result, in ``add_batch_tokens`` order.
BATCH_COUNT_KEYS = ("input", "output", "cache_write", "cache_read")


@dataclass
class TokenUsage:
    """Accumulated API token usage for a pipeline run."""

    input_tokens: int = 0
    output_tokens: int = 0
    api_calls: int = 0
    # Prompt-caching counters (issue athenaeum#230). ``input_tokens`` from the API
    # excludes cached tokens, so these accumulate separately: creation is
    # billed at ~1.25x the input rate, reads at ~0.1x.
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    # Batch API counters (issue athenaeum#236). Batch traffic is folded into the
    # main counters above (so totals and the run-summary log include it)
    # AND tracked separately here so ``estimated_cost_usd`` can apply the
    # Batch API's 50% discount to exactly the batch-attributed share.
    batch_input_tokens: int = 0
    batch_output_tokens: int = 0
    batch_cache_creation_input_tokens: int = 0
    batch_cache_read_input_tokens: int = 0
    #: ``batch id -> knob`` of the collected batches whose cost is in these
    #: counters (athenaeum#4188); the spend-ledger row names them.
    batch_ids: dict[str, str] = field(default_factory=dict)
    #: ``batch id -> per-model token counts`` for the same batches, so a row
    #: writer can leave out a batch the ledger already names.
    batch_counts: dict[str, list[dict[str, Any]]] = field(default_factory=dict, repr=False)
    #: The run type a late-booked row repeats (athenaeum#4188).
    run_type: str = ""
    # Per-model attribution (issue athenaeum#247). Keyed by the model-id string the
    # call site passed to ``messages.create``; each value tracks the same
    # six counters as the scalar fields above but for THAT model's share.
    # The scalar fields stay authoritative for totals/run-summary; this
    # dict is the additive subset that carries a model tag, letting
    # ``estimated_cost_usd`` price tagged tokens per model and fall back to
    # the blended rate for the untagged remainder. Excluded from ``repr``
    # to keep run-summary logging concise.
    per_model: dict[str, dict[str, int]] = field(default_factory=dict, repr=False)
    # Per-knob attribution (issue athenaeum#781). Keyed by the model-KNOB string
    # (``classify`` / ``write`` / ``resolve`` / ``topic`` / ``reasoning_t1`` /
    # ``reasoning_t2`` — see ``prompt_registry._META_ROWS``, the single source
    # of truth) that the call site already passes to
    # :func:`athenaeum.spend_settings.resolve_model`. Mirrors ``per_model`` exactly:
    # same bucket shape, same additive-subset pattern (the scalar totals
    # above stay authoritative; this dict never feeds cost estimation, it is
    # purely a WHERE-did-the-tokens-go breakdown for ``athenaeum spend
    # --by-knob``). Excluded from ``repr`` to keep run-summary logging concise.
    per_knob: dict[str, dict[str, int]] = field(default_factory=dict, repr=False)
    # Per-surface attribution (issue athenaeum#1289). A SIBLING of ``per_knob``,
    # not a reshape — same bucket shape, same additive-subset, opt-in-only
    # pattern (only tagged when a call site passes ``surface=``; the scalar
    # totals above stay authoritative). Keyed by one of the six
    # ``SURFACE_*`` constants declared above :class:`TokenUsage` — the
    # non-batched surfaces batch.py's module docstring enumerates. Unlike
    # ``per_knob``/``per_model``, this dict does NOT need every call site in
    # the codebase to tag it to be useful: ``athenaeum.spend.tokens_by_surface``
    # computes an ``unattributed`` remainder (``usage.input_tokens`` minus the
    # sum of every explicitly-tagged surface here) at report time, so the
    # conservation property (named surfaces + unattributed == total input)
    # holds without this dict itself needing to be exhaustive. Excluded from
    # ``repr`` to keep run-summary logging concise.
    per_surface: dict[str, dict[str, int]] = field(default_factory=dict, repr=False)
    # Subscription-covered flag (issue athenaeum#330). When the run is served by the
    # ``claude-cli`` provider, the operator's Claude Code SUBSCRIPTION pays for
    # the tokens — there is no per-token API bill. Token COUNTS still
    # accumulate (and appear in the run summary) exactly as for the API
    # backend, but ``estimated_cost_usd`` reports $0 rather than pricing the
    # tokens at list rates. Set once at run start by the caller that resolved
    # the provider; defaults False so the API backend is unchanged.
    subscription_covered: bool = False
    # Tier-3 merge-call echo accounting (issue athenaeum#1184). ``merge_calls`` counts
    # every ``tier3_merge`` / ``tier3_merge_full`` LLM call (patch attempt AND
    # a subsequent full-echo fallback each count separately — they are two
    # distinct calls with two distinct prompts); ``merge_echoed_chars`` sums,
    # across those same calls, how many chars of the EXISTING page body each
    # call's prompt embedded (capped the same way the merge prompt itself
    # caps it — see ``tiers.record_merge_echo``'s call sites). Together these
    # give ``echoed_chars_per_call`` — the ~84%-of-prompt-is-echo cost term
    # athenaeum#1167 measured but nothing before this issue tracked per run.
    merge_calls: int = 0
    merge_echoed_chars: int = 0
    # Tier-3 create-path preamble guard (issue athenaeum#1171). A create
    # response can open with first-person planning/meta-commentary (e.g.
    # "Looking at the new observation, I need to...") that must never reach
    # a persisted page body — see ``athenaeum.tiers.strip_planning_preamble``.
    # ``preamble_stripped`` counts creates where such a leading preamble was
    # detected and removed, WITH substantive content surviving underneath
    # (the common case). ``preamble_rejected`` counts creates where the
    # preamble was the entire response — stripping it left nothing
    # substantive, so the create was rejected outright (see
    # ``athenaeum.tiers.PreambleOnlyResponseError``) rather than persist an
    # empty page. Additive across a run, same convention as ``merge_calls``
    # above; rendered in ``librarian-run-summary`` only when non-zero.
    preamble_stripped: int = 0
    preamble_rejected: int = 0
    # Issue athenaeum#1177: ATTEMPT vs SUCCESS, tracked independently of
    # ``api_calls`` (whose own increment convention already differs by call
    # site — see ``add()`` vs ``add_tokens()``'s docstrings — and which this
    # issue does not change, to avoid disturbing its existing cost-estimation/
    # spend-ledger/test surface). A four-day incident (credits exhausted,
    # every entity-phase Tier-2/3 call raising ``BadRequestError``) showed
    # ``api_calls`` alone cannot answer "did this run actually try anything":
    # the entity-phase call sites only ever bumped ``api_calls`` via
    # ``add()``, which is reached ONLY after a successful response, so an
    # all-failing run reported ``api_calls == 0`` -- indistinguishable from a
    # genuinely idle run with nothing to do, which is exactly what let the
    # ``athenaeum.zero_yield`` alarm's ``consecutive`` counter stay at 0
    # through the whole incident (see ``librarian._zero_yield_tripped``).
    #
    # ``attempted_calls`` is bumped by :meth:`record_attempt`, called by a
    # call site immediately BEFORE it dispatches a request -- mirrors the
    # pre-existing manual ``usage.api_calls += 1`` pattern the C4
    # detector/resolver loop (``merge.py``) already used for its OWN
    # attempt-before-call counting, now also wired into the entity phase's
    # shared ``tiers._timed_llm_call`` choke point (issue athenaeum#1177) so
    # EVERY LLM-serving phase's attempts are visible here, not just C4's.
    #
    # ``succeeded_calls`` is bumped inside :meth:`add_tokens` itself (called
    # ONLY when a real response's token/cache counts are being recorded) so
    # it is accurate for every current ``add_tokens``/``add`` call site with
    # no per-site changes beyond the two above. A call that attempted but
    # never landed a response (retries exhausted, a non-transient error
    # degrading the caller to a fallback) bumps ``attempted_calls`` but NOT
    # ``succeeded_calls`` -- the disagreement AC athenaeum#1177 asks for: a
    # counter must not be able to claim results a zero-token ledger
    # contradicts.
    attempted_calls: int = 0
    succeeded_calls: int = 0
    # Tier-3 merge decision counters (issue athenaeum#1463). A merge response
    # (patch-mode JSON, or the full-echo ``ADDS_NEW_CLAIM:`` sentinel) now
    # reports whether the observation adds any new claim at all.
    # ``citation_only_merges`` counts a response that said ``false`` — the
    # page body was left otherwise unchanged and only the source was
    # recorded as a citation (``tiers._append_source_citation``).
    # ``full_merges`` counts a response that resulted in an actual body
    # rewrite, exactly as every merge behaved before this field existed
    # (``true``, missing, or unparseable all count here — "never worse than
    # today" for anything but an explicit ``false``). Incremented inside
    # ``tiers.parse_merge_ops_response`` / ``tiers.parse_tier3_merge`` — the
    # ONE choke point each of the patch-mode and full-echo response shapes
    # pass through on BOTH the synchronous and Batch API transports (mirrors
    # ``preamble_stripped``/``preamble_rejected`` above: no separate
    # per-transport accumulator is needed). Rendered in
    # ``librarian-run-summary`` only when non-zero.
    citation_only_merges: int = 0
    full_merges: int = 0
    # ``malformed_merges`` counts a full-echo merge reply with no usable body
    # that was neither an explicit ``ADDS_NEW_CLAIM: false`` nor ``ESCALATE:``
    # (issue athenaeum#2739): the observation was dropped, not judged
    # redundant. Incremented in ``tiers.parse_tier3_merge``; rendered in
    # ``librarian-run-summary`` only when non-zero.
    malformed_merges: int = 0
    # ``unverified_escalations`` counts merge ``ESCALATE:`` replies that did not
    # quote both sides and were queued as unverified (athenaeum#4227).
    # Incremented in ``tiers._model_escalation``; rendered only when non-zero.
    unverified_escalations: int = 0
    # Per-hinted-candidate decisions (issue athenaeum#1866). Each tuple is
    # ``(uid, tier, verdict)``: ``uid`` is a person-registry uid the tier-0
    # consult passed to tier 2 as a hint candidate; ``tier`` is whichever
    # stage made the FINAL call for that candidate this file (``"classify"``
    # when tier 2 never proposed a claim, or dropped one before it reached
    # tier 3; ``"write_merge"`` when a proposed claim reached
    # ``tiers.tier3_merge``); ``verdict`` is one of ``not_asserted`` /
    # ``merged`` / ``citation_only`` / ``subject_mismatch`` / ``dropped``
    # (see ``athenaeum.models.ProcessingResult.person_hint_decisions`` for
    # the per-file view this accumulates from). Appended directly inside
    # ``tiers.parse_merge_ops_response``/``tiers.tier3_merge`` for the
    # write-merge tier, mirroring the ``citation_only_merges``/
    # ``full_merges`` out-param convention immediately above — no separate
    # per-transport accumulator, since this field is populated ONLY on the
    # synchronous entity-phase path the person-hint step runs on (batch.py
    # does not run the person-registry step — see athenaeum#1866's "out of
    # scope"). Excluded from ``repr`` to keep run-summary logging concise.
    person_hint_decisions: list[tuple[str, str, str]] = field(
        default_factory=list, repr=False
    )

    def record_attempt(self) -> None:
        """Record ONE call about to be dispatched, before its outcome is known.

        Call this immediately before the request goes out (issue
        athenaeum#1177) -- both from the entity phase's shared
        ``tiers._timed_llm_call`` choke point AND from merge.py's C4
        detector/resolver loop, which ALREADY pre-increments its own
        ``usage.api_calls``/local ``haiku_calls``/``resolve_calls`` counters
        for its own per-phase summary line; this method's counter is
        additive and separate -- a single RUN-LEVEL "was anything actually
        attempted" signal spanning every phase, which nothing before this
        issue aggregated in one place.
        """
        self.attempted_calls += 1

    def record_merge_echo(self, echoed_chars: int) -> None:
        """Record one Tier-3 merge LLM call's echoed-existing-page char count.

        Called once per ``tier3_merge``/``tier3_merge_full`` API call (issue
        athenaeum#1184) — a patch attempt that falls back to full-echo records
        TWICE, once per call, since each is its own prompt/response/cost.
        """
        self.merge_calls += 1
        self.merge_echoed_chars += max(0, echoed_chars)

    def _tag_model(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cache_creation_input_tokens: int,
        cache_read_input_tokens: int,
        *,
        is_batch: bool,
    ) -> None:
        """Accumulate this call's counts into the per-model subset (athenaeum#247)."""
        bucket = self.per_model.setdefault(
            model,
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "batch_input_tokens": 0,
                "batch_output_tokens": 0,
                "batch_cache_creation_input_tokens": 0,
                "batch_cache_read_input_tokens": 0,
            },
        )
        bucket["input_tokens"] += input_tokens
        bucket["output_tokens"] += output_tokens
        bucket["cache_creation_input_tokens"] += cache_creation_input_tokens
        bucket["cache_read_input_tokens"] += cache_read_input_tokens
        if is_batch:
            bucket["batch_input_tokens"] += input_tokens
            bucket["batch_output_tokens"] += output_tokens
            bucket["batch_cache_creation_input_tokens"] += cache_creation_input_tokens
            bucket["batch_cache_read_input_tokens"] += cache_read_input_tokens

    def _tag_knob(
        self,
        knob: str,
        input_tokens: int,
        output_tokens: int,
        cache_creation_input_tokens: int,
        cache_read_input_tokens: int,
        *,
        is_batch: bool,
    ) -> None:
        """Accumulate this call's counts into the per-knob subset (athenaeum#781).

        Same bucket shape and accumulation rule as :meth:`_tag_model` — kept
        as a separate method (rather than a shared helper parametrized on
        the target dict) so each call site can tag model and knob
        independently, exactly mirroring how ``model=`` already works.
        """
        bucket = self.per_knob.setdefault(
            knob,
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "batch_input_tokens": 0,
                "batch_output_tokens": 0,
                "batch_cache_creation_input_tokens": 0,
                "batch_cache_read_input_tokens": 0,
            },
        )
        bucket["input_tokens"] += input_tokens
        bucket["output_tokens"] += output_tokens
        bucket["cache_creation_input_tokens"] += cache_creation_input_tokens
        bucket["cache_read_input_tokens"] += cache_read_input_tokens
        if is_batch:
            bucket["batch_input_tokens"] += input_tokens
            bucket["batch_output_tokens"] += output_tokens
            bucket["batch_cache_creation_input_tokens"] += cache_creation_input_tokens
            bucket["batch_cache_read_input_tokens"] += cache_read_input_tokens

    def _tag_surface(
        self,
        surface: str,
        input_tokens: int,
        output_tokens: int,
        cache_creation_input_tokens: int,
        cache_read_input_tokens: int,
        *,
        is_batch: bool,
    ) -> None:
        """Accumulate this call's counts into the per-surface subset (athenaeum#1289).

        Same bucket shape and accumulation rule as :meth:`_tag_knob` /
        :meth:`_tag_model` — kept as its own method for the same reason:
        each call site tags model/knob/surface independently.
        """
        bucket = self.per_surface.setdefault(
            surface,
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "batch_input_tokens": 0,
                "batch_output_tokens": 0,
                "batch_cache_creation_input_tokens": 0,
                "batch_cache_read_input_tokens": 0,
            },
        )
        bucket["input_tokens"] += input_tokens
        bucket["output_tokens"] += output_tokens
        bucket["cache_creation_input_tokens"] += cache_creation_input_tokens
        bucket["cache_read_input_tokens"] += cache_read_input_tokens
        if is_batch:
            bucket["batch_input_tokens"] += input_tokens
            bucket["batch_output_tokens"] += output_tokens
            bucket["batch_cache_creation_input_tokens"] += cache_creation_input_tokens
            bucket["batch_cache_read_input_tokens"] += cache_read_input_tokens

    def add(
        self,
        input_tokens: int,
        output_tokens: int,
        cache_creation_input_tokens: int = 0,
        cache_read_input_tokens: int = 0,
        model: str | None = None,
        knob: str | None = None,
        surface: str | None = None,
    ) -> None:
        """Record tokens from one API call.

        *model* (issue athenaeum#247) is the serving model-id; when given, the
        counts are additionally attributed to that model for per-model
        cost estimation. Untagged calls fall back to the blended rate.

        *knob* (issue athenaeum#781) is the model-KNOB string (``classify`` /
        ``write`` / ``resolve`` / ``topic`` / ``reasoning_t1`` /
        ``reasoning_t2``) the call site already passes to
        :func:`athenaeum.spend_settings.resolve_model`; when given, the counts are
        additionally attributed to that knob in :attr:`per_knob`, mirroring
        *model*'s ``per_model`` accumulation.

        *surface* (issue athenaeum#1289) is one of the ``SURFACE_*`` constants
        declared above this class; when given, the counts are additionally
        attributed to that surface in :attr:`per_surface`, mirroring *knob*'s
        accumulation. Independent of *model*/*knob* — a call site may pass
        any subset of the three.
        """
        self.add_tokens(
            input_tokens,
            output_tokens,
            cache_creation_input_tokens,
            cache_read_input_tokens,
            model=model,
            knob=knob,
            surface=surface,
        )
        self.api_calls += 1

    def add_tokens(
        self,
        input_tokens: int,
        output_tokens: int,
        cache_creation_input_tokens: int = 0,
        cache_read_input_tokens: int = 0,
        model: str | None = None,
        knob: str | None = None,
        surface: str | None = None,
    ) -> None:
        """Accumulate token counters WITHOUT counting an API call (athenaeum#239).

        For callees whose orchestrating call site counts ``api_calls``
        separately (attempt counting — e.g. the merge-phase detector/
        resolver loop and the athenaeum#188 reresolve pass): the call site bumps
        ``api_calls`` before the request; the callee lands the response's
        token + cache counts here once they are known.

        *model* (issue athenaeum#247) optionally tags the serving model-id for
        per-model cost attribution. *knob* (issue athenaeum#781) optionally tags the
        model-knob for per-knob attribution (:attr:`per_knob`) — independent
        of *model*, exactly mirroring how the two kwargs already coexist at
        every real call site (both sourced from the same config resolution).
        *surface* (issue athenaeum#1289) optionally tags one of the six declared
        non-batched surfaces for per-surface attribution (:attr:`per_surface`)
        — independent of *model*/*knob*, same opt-in pattern.

        Also bumps :attr:`succeeded_calls` (issue athenaeum#1177) — this
        method is called ONLY when a real response's counts are known
        (every current call site: ``add()``, ``add_batch_tokens()``, the C4
        detector/resolver's own successful responses, the athenaeum#188
        reresolve pass), so it is the single accurate place to count
        genuine successes, independent of whatever attempt-counting
        convention (or lack of one) the call site otherwise uses.
        """
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.cache_creation_input_tokens += cache_creation_input_tokens
        self.cache_read_input_tokens += cache_read_input_tokens
        self.succeeded_calls += 1
        if model:
            self._tag_model(
                model,
                input_tokens,
                output_tokens,
                cache_creation_input_tokens,
                cache_read_input_tokens,
                is_batch=False,
            )
        if knob:
            self._tag_knob(
                knob,
                input_tokens,
                output_tokens,
                cache_creation_input_tokens,
                cache_read_input_tokens,
                is_batch=False,
            )
        if surface:
            self._tag_surface(
                surface,
                input_tokens,
                output_tokens,
                cache_creation_input_tokens,
                cache_read_input_tokens,
                is_batch=False,
            )

    def _add_counts(
        self, counts: list[dict[str, Any]], knob: str, sign: int = 1
    ) -> None:
        """Add (or with *sign* -1, take out) one batch's per-model counts."""
        for entry in counts:
            inp, out, write, read = (
                sign * int(entry.get(k) or 0) for k in BATCH_COUNT_KEYS
            )
            self.add_batch_tokens(
                inp, out, write, read, model=entry.get("model"), knob=knob or None
            )

    def book_batch(self, batch_id: str, knob: str, counts: list[dict[str, Any]]) -> None:
        """Book a collected batch: its tokens and its id arrive together.

        The new state is built aside and swapped in with one assignment, so a
        signal handler writing the spend row sees both or neither
        (athenaeum#4188).
        """
        staged = copy.deepcopy(self)
        staged._add_counts(counts, knob)
        if any(entry.get(k) for entry in counts for k in BATCH_COUNT_KEYS):
            staged.batch_ids[batch_id] = knob
            staged.batch_counts[batch_id] = counts
        self.__dict__ = staged.__dict__

    def without_batches(self, batch_ids: set[str]) -> "TokenUsage":
        """A copy with the tokens and ids of *batch_ids* taken out."""
        pruned = copy.deepcopy(self)
        for batch_id in batch_ids:
            knob = pruned.batch_ids.pop(batch_id, "")
            pruned._add_counts(pruned.batch_counts.pop(batch_id, []), knob, sign=-1)
        for buckets in (pruned.per_model, pruned.per_knob):
            for name in [n for n, b in buckets.items() if not any(b.values())]:
                del buckets[name]
        return pruned

    def add_batch_tokens(
        self,
        input_tokens: int,
        output_tokens: int,
        cache_creation_input_tokens: int = 0,
        cache_read_input_tokens: int = 0,
        model: str | None = None,
        knob: str | None = None,
        surface: str | None = None,
    ) -> None:
        """Accumulate token counters from a Batch API result (athenaeum#236).

        Folds the counts into the main counters (so ``total_tokens`` and
        the run-summary line include batch traffic) and additionally into
        the batch-attributed counters so ``estimated_cost_usd`` applies
        the Batch API's 50% discount. Does NOT bump ``api_calls`` — batch
        call sites count one attempt per request at batch-assembly time
        (budget enforcement point, mirroring :meth:`add_tokens`'s
        attempt-counting contract from athenaeum#239).

        *model* (issue athenaeum#247) optionally tags the serving model-id; the
        batch share is attributed per model so the 50% discount composes
        with that model's rates. *knob* (issue athenaeum#781) optionally tags the
        model-knob; the batch share is attributed per knob the same way.
        *surface* (issue athenaeum#1289) optionally tags one of the six declared
        non-batched surfaces; the batch share is attributed per surface the
        same way. (In practice a batched call and a "declared non-batched
        surface" tag are mutually exclusive by construction — batch.py never
        routes any of the six through this method — but the kwarg is threaded
        through for the same reason *model*/*knob* are: symmetry, and so a
        future batched surface is not a special case to add later.)
        """
        # Accumulate into the scalar + per-model/per-knob/per-surface counters
        # once (untagged remainder stays blended); add_tokens with
        # model=None/knob=None/surface=None here so the batch share is tagged
        # via _tag_model / _tag_knob / _tag_surface below with is_batch=True.
        self.add_tokens(
            input_tokens,
            output_tokens,
            cache_creation_input_tokens,
            cache_read_input_tokens,
        )
        self.batch_input_tokens += input_tokens
        self.batch_output_tokens += output_tokens
        self.batch_cache_creation_input_tokens += cache_creation_input_tokens
        self.batch_cache_read_input_tokens += cache_read_input_tokens
        if model:
            self._tag_model(
                model,
                input_tokens,
                output_tokens,
                cache_creation_input_tokens,
                cache_read_input_tokens,
                is_batch=True,
            )
        if knob:
            self._tag_knob(
                knob,
                input_tokens,
                output_tokens,
                cache_creation_input_tokens,
                cache_read_input_tokens,
                is_batch=True,
            )
        if surface:
            self._tag_surface(
                surface,
                input_tokens,
                output_tokens,
                cache_creation_input_tokens,
                cache_read_input_tokens,
                is_batch=True,
            )

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def billable_tokens(self) -> int:
        """Cache-inclusive token count (issue athenaeum#1137).

        ``total_tokens`` (above) excludes prompt-caching traffic (issue
        athenaeum#230) — correct for the metered API path, where cache
        creation/read are priced and reported separately via
        ``estimated_cost_usd``. The ``claude-cli`` SUBSCRIPTION path is
        different: its quota is consumed by cache traffic too, and a real
        recorded run measured 254 input + 59,916 output tokens against
        1,169,154 cache-creation + 2,144,653 cache-read tokens — a
        subscription ceiling gated on ``total_tokens`` alone undercounts
        real consumption by ~56x. This is the cache-inclusive counter the
        subscription branch of :func:`athenaeum.spend.ceiling_tripped` (and
        :func:`athenaeum.spend.spend_today`) compares against instead.

        Deliberately a SEPARATE counter from ``total_tokens`` rather than a
        redefinition of it: ``total_tokens`` is a cross-repo contract (see
        :func:`athenaeum.spend.tokens_by_model`'s docstring) matching
        hestia's ``cost-ledger.ts`` ``CostLedgerTokens`` shape, which
        excludes cache by definition — redefining it would silently change
        what hestia reads.

        Batch API tokens (issue athenaeum#236) are NOT added a second time
        here: :meth:`add_batch_tokens` already folds them into the four
        scalar counters below via ``add_tokens`` (see that method's body),
        so they are already included in each of the four terms summed here.
        """
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_creation_input_tokens
            + self.cache_read_input_tokens
        )

    @staticmethod
    def _cost_for(
        input_tokens: int,
        output_tokens: int,
        cache_creation_input_tokens: int,
        cache_read_input_tokens: int,
        batch_input_tokens: int,
        batch_output_tokens: int,
        batch_cache_creation_input_tokens: int,
        batch_cache_read_input_tokens: int,
        rates_usd_per_mtok: tuple[float, float],
    ) -> float:
        """Price one model's share at *rates*, composing cache + batch (athenaeum#247).

        ``input_tokens`` from the API excludes cached tokens, so the cache
        counters are folded in at the documented multipliers (athenaeum#239): cache
        writes bill at 1.25x the input rate, cache reads at ~0.1x. Batch
        API traffic (athenaeum#236) bills at 50% of the synchronous rate, so half of
        the batch-attributed share is subtracted.
        """
        input_rate = rates_usd_per_mtok[0] / 1_000_000
        output_rate = rates_usd_per_mtok[1] / 1_000_000
        cost = (
            input_tokens * input_rate
            + output_tokens * output_rate
            + cache_creation_input_tokens * input_rate * 1.25
            + cache_read_input_tokens * input_rate * 0.10
        )
        batch_cost = (
            batch_input_tokens * input_rate
            + batch_output_tokens * output_rate
            + batch_cache_creation_input_tokens * input_rate * 1.25
            + batch_cache_read_input_tokens * input_rate * 0.10
        )
        return cost - 0.5 * batch_cost

    @property
    def estimated_cost_usd(self) -> float:
        """Estimate cost with per-model attribution (issue athenaeum#247).

        Tokens tagged with a known model (via the ``model=`` kwarg on the
        accumulation methods) price at that model's rates from the ACTIVE
        rate table (:data:`_ACTIVE_MODEL_RATES_USD_PER_MTOK` — the code
        default until an ``athenaeum run`` replaces it with the operator's
        ``athenaeum.yaml`` ``pricing:`` section, issue athenaeum#783), matched by
        longest id prefix. Tokens accumulated WITHOUT a model tag — or
        tagged with an id that matches no known prefix (e.g. routed through
        a proxy) — fall back to the blended rate ($1.50/M input, $7.50/M
        output). The cache multipliers (athenaeum#239) and the Batch API 50%
        discount (athenaeum#236) compose unchanged per model.

        Caveat: untagged/unknown-model traffic is still only approximated
        at the blended rate; it cannot be attributed to a specific model.

        Subscription-covered runs (issue athenaeum#330 ``claude-cli`` backend) short-
        circuit to $0: the operator's Claude Code subscription pays for the
        tokens, so pricing them at API list rates would be wrong. The token
        COUNTS remain in the accumulators and the run summary.
        """
        if self.subscription_covered:
            return 0.0
        return self._cost_at_api_rates()

    @property
    def notional_cost_usd(self) -> float:
        """Counterfactual API-rate cost of this run's tokens (issue athenaeum#487).

        The same per-model pricing as :attr:`estimated_cost_usd` but WITHOUT the
        subscription short-circuit — what these tokens WOULD have cost at API
        list rates even when the operator's Claude Code subscription actually
        paid $0 for them. It lets a subscription ledger row report a labelled
        counterfactual (``notional_usd``) instead of reading as $0 of activity,
        while ``estimated_cost_usd`` stays the real-dollars-paid figure ($0 on
        the subscription path). The two are NEVER summed — a reader keys on the
        row's ``billing_mode`` to choose which applies.
        """
        return self._cost_at_api_rates()

    def _cost_at_api_rates(self) -> float:
        """Price every accumulated token at API list rates, per model (athenaeum#247).

        Extracted from :attr:`estimated_cost_usd` so the provider-tagged
        estimate and the notional counterfactual (athenaeum#487) share one
        implementation rather than drifting apart.
        """
        total = 0.0
        # Per-model tagged share at each model's own rates.
        tagged = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "batch_input_tokens": 0,
            "batch_output_tokens": 0,
            "batch_cache_creation_input_tokens": 0,
            "batch_cache_read_input_tokens": 0,
        }
        for model, bucket in self.per_model.items():
            for key in tagged:
                tagged[key] += bucket.get(key, 0)
            total += self._cost_for(
                bucket.get("input_tokens", 0),
                bucket.get("output_tokens", 0),
                bucket.get("cache_creation_input_tokens", 0),
                bucket.get("cache_read_input_tokens", 0),
                bucket.get("batch_input_tokens", 0),
                bucket.get("batch_output_tokens", 0),
                bucket.get("batch_cache_creation_input_tokens", 0),
                bucket.get("batch_cache_read_input_tokens", 0),
                _rates_for_model(model),
            )
        # Untagged remainder (scalar totals minus the tagged subset) priced
        # at the blended rate. Clamped at 0 so a hypothetical double-count
        # can never make the remainder negative.
        blended_rates = (_BLENDED_INPUT_USD_PER_MTOK, _BLENDED_OUTPUT_USD_PER_MTOK)
        total += self._cost_for(
            max(self.input_tokens - tagged["input_tokens"], 0),
            max(self.output_tokens - tagged["output_tokens"], 0),
            max(
                self.cache_creation_input_tokens
                - tagged["cache_creation_input_tokens"],
                0,
            ),
            max(self.cache_read_input_tokens - tagged["cache_read_input_tokens"], 0),
            max(self.batch_input_tokens - tagged["batch_input_tokens"], 0),
            max(self.batch_output_tokens - tagged["batch_output_tokens"], 0),
            max(
                self.batch_cache_creation_input_tokens
                - tagged["batch_cache_creation_input_tokens"],
                0,
            ),
            max(
                self.batch_cache_read_input_tokens
                - tagged["batch_cache_read_input_tokens"],
                0,
            ),
            blended_rates,
        )
        return total


def cost_for_token_bucket(model: str | None, bucket: dict[str, int]) -> float:
    """Price ONE ledger ``tokens_by_model`` bucket at the ACTIVE rates (athenaeum#788).

    *bucket* is a single value from a spend-ledger record's ``tokens_by_model``
    map (issue athenaeum#487): the core ``{input, output, total}`` plus athenaeum's
    cache/batch detail keys. ``total`` is ignored — it is a derived convenience
    field (``input + output``, excluding cache) and pricing it would double-count.

    Exists so ``athenaeum spend --reprice`` (issue athenaeum#788) recomputes a
    historical row through the SAME arithmetic that wrote it — the cache
    multipliers and the Batch API 50% discount of :meth:`TokenUsage._cost_for`,
    at the same longest-prefix rates of :func:`_rates_for_model` — instead of
    reimplementing the formula in :mod:`athenaeum.spend` where it would silently
    drift from this one. Reads the ACTIVE table, so an ``athenaeum.yaml``
    ``pricing:`` override installed via :func:`configure_model_rates` reprices at
    the operator's current rates, which is the whole point of athenaeum#788.

    Note the deliberate asymmetry with :meth:`TokenUsage._cost_at_api_rates`:
    that method prices an untagged REMAINDER at the blended fallback, derived by
    subtracting the tagged subset from the run's scalar totals. A ledger row's
    per-model map carries no such remainder — a row that tagged no model has an
    EMPTY map and is *unpriceable* (see :func:`athenaeum.spend.summarize`), a
    state the repricing consumer must report rather than silently price at the
    blended rate. So this function prices exactly what it is given, and never
    reaches the blended fallback for an untagged row.
    """
    return TokenUsage._cost_for(
        int(bucket.get("input", 0) or 0),
        int(bucket.get("output", 0) or 0),
        int(bucket.get("cache_creation_input_tokens", 0) or 0),
        int(bucket.get("cache_read_input_tokens", 0) or 0),
        int(bucket.get("batch_input_tokens", 0) or 0),
        int(bucket.get("batch_output_tokens", 0) or 0),
        int(bucket.get("batch_cache_creation_input_tokens", 0) or 0),
        int(bucket.get("batch_cache_read_input_tokens", 0) or 0),
        _rates_for_model(model),
    )


def cache_usage_counts(response: object) -> tuple[int, int, int, int]:
    """Extract token counts from an Anthropic API response (issue athenaeum#230).

    Returns ``(input_tokens, output_tokens, cache_creation_input_tokens,
    cache_read_input_tokens)``. Missing or non-int fields coerce to 0 so
    callers can log/accumulate without guarding against older SDK shapes
    or test doubles that omit the cache fields.

    **Usage-normalization contract (issue athenaeum#786's implementer note):**
    every :class:`athenaeum.provider.LLMBackend` response MUST expose a
    ``.usage`` object carrying these four counters (see
    :class:`athenaeum.provider.LLMUsage`) — this function is the ONE seam
    every call site funnels a response through before accumulating into
    :class:`TokenUsage`, so it is where a backend that normalizes its usage
    onto the wrong shape (or drops it entirely) is caught, rather than left to
    each adapter's good behavior. A response with NO ``.usage`` at all reads
    as $0 / 0 tokens downstream with no error — the same failure class as the
    Fable/Mythos pricing gap that motivated this note — so that case is
    flagged loudly here (a coerced-to-zero individual FIELD, e.g. a real SDK
    response's ``cache_creation_input_tokens=None`` on a no-cache-breakpoint
    call, is legitimate and stays silent; a missing ``.usage`` object
    entirely is not).
    """
    usage = getattr(response, "usage", None)
    if usage is None:
        log.warning(
            "cache_usage_counts: response has no .usage attribute — this "
            "reads as $0/0-tokens downstream; if a backend adapter produced "
            "this response, it is almost certainly a usage-normalization bug "
            "(see the LLMUsage contract in athenaeum.provider), not a "
            "genuinely usage-less call"
        )

    def _count(name: str) -> int:
        value = getattr(usage, name, 0)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    return (
        _count("input_tokens"),
        _count("output_tokens"),
        _count("cache_creation_input_tokens"),
        _count("cache_read_input_tokens"),
    )


@dataclass
class ProcessingResult:
    """Result of processing one raw file."""

    raw_file: RawFile
    created: list[WikiEntity] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    escalated: list[EscalationItem] = field(default_factory=list)
    #: True when the raw file must stay on disk after this result (issue
    #: athenaeum#2360): a configured-type raw the tier-0 structured upsert
    #: refused. The entity loop otherwise unlinks every raw whose
    #: ``process_one`` returned normally, so without this flag a refusal would
    #: silently destroy the only copy of the update.
    retain_raw: bool = False
    #: True when ``retain_raw``'s refusal is BY DESIGN and expected on every
    #: run, rather than a failure accruing toward recovery (issue
    #: athenaeum#2363). The structured-upsert refusal above is a transient
    #: failure the athenaeum#663 stuck-file ledger / athenaeum#1185 backoff
    #: should track toward its threshold -- it is expected to clear once the
    #: target page's conflict is resolved. A never-ingest match
    #: (:mod:`athenaeum.never_ingest`) is different: its own module docstring
    #: documents the gate as re-evaluated and re-refused idempotently every
    #: run, so retaining it is never "progress pending" -- it is the
    #: permanent, correct outcome. Without this flag, every never-ingest
    #: file would inevitably cross the stuck threshold purely by being what
    #: it is. Ignored when ``retain_raw`` is False.
    retain_raw_by_design: bool = False
    #: True when a page of this raw was refused for another reason than privacy
    #: (athenaeum#4002), so that a held page beside it does not make the raw wait.
    refused_otherwise: bool = False
    #: Items of a MIXED raw the relevance policy dropped while the rest of the
    #: raw compiled (issue athenaeum#2644): :class:`athenaeum.relevance_policy.
    #: RelevanceDrop` records the entity loop turns into drop-ledger rows. Empty
    #: for a raw the policy dropped WHOLE (that rides ``skipped`` and the
    #: ordinary "created/updated nothing" drop path) and for every raw when no
    #: policy file exists.
    relevance_drops: list[Any] = field(default_factory=list)
    #: Count of Tier-2 classification responses that dropped ALL entities
    #: because no parseable JSON array could be recovered (issue athenaeum#472). Almost
    #: always 0 or 1 per file; surfaced as ``degraded=N`` in the run summary.
    degraded: int = 0
    #: Count of Tier-2 classification responses that dropped ALL entities
    #: because they were TRUNCATED at the output-token budget
    #: (``stop_reason == "max_tokens"``, issue athenaeum#476). Kept SEPARATE from
    #: ``degraded`` — a truncation is fixed by a bigger budget, not escaping —
    #: and surfaced as ``truncated=N`` in the run summary.
    truncated: int = 0
    #: Count of Tier-1 programmatic matches this file produced (issue athenaeum#1184)
    #: — the fan-out driver: one match is one existing entity a raw file's
    #: index-key hits dispatched a merge decision for. Set by the caller right
    #: after ``tier1_programmatic_match`` runs; stays 0 on any early-return
    #: path that never reaches Tier 1 (e.g. the Tier-0 do-not-email/handle
    #: short-circuits), which is correct — those paths dispatch no matches.
    matched: int = 0
    #: Count of merges this file bound onto an existing page via its own
    #: top-level ``uid:`` frontmatter, bypassing name resolution entirely
    #: (issue athenaeum#1982). Set by ``athenaeum.compile_file.process_one``'s
    #: uid-bind step, BEFORE Tier 1/2 ever run, whenever the declared uid
    #: resolves to an existing page. Surfaced as ``uid_bound=N`` in the run
    #: summary, beside ``created``/``updated``/``escalated``.
    uid_bound: int = 0
    #: Count of files this file's uid-bind step declined to bind because the
    #: declared ``uid:`` matched no existing page (issue athenaeum#1982 AC2)
    #: — the file fell back to today's name resolution instead. Surfaced as
    #: ``uid_bind_unresolved=N`` in the run summary (only when non-zero,
    #: mirroring the ``degraded``/``truncated`` convention).
    uid_bind_unresolved: int = 0
    #: Count of uid-bound merges (above) whose bound page's own ``name:``
    #: differed from the raw file's declared ``name:`` (issue athenaeum#1982
    #: AC3) — the merge still bound by uid; this is a counter only, never a
    #: refusal. Surfaced as ``uid_bind_mismatch=N`` in the run summary (only
    #: when non-zero, same convention as ``uid_bind_unresolved``).
    uid_bind_mismatch: int = 0
    #: Count of oversize pages ``librarian.oversize_page_action: log_demote``
    #: actually moved into the preserved-log area this run (issue
    #: athenaeum#1248 — ``EscalationItem.conflict_type ==
    #: "oversize_log_demote"``). Derived from ``escalated`` by conflict_type
    #: — see ``athenaeum.compile_file._apply_tier3_results`` — rather than
    #: tracked as an independent counter, so it can never drift out of sync
    #: with what was actually escalated. Surfaced as
    #: ``oversize_log_demoted=N`` in the run summary, mirroring the
    #: degraded/truncated convention above.
    #:
    #: Issue athenaeum#2550 removed this field's two siblings,
    #: ``oversize_suppressed`` (``review``'s old escalate-and-count shape,
    #: dead since athenaeum#2078's "flag needs_split and merge anyway"
    #: ruling) and ``oversize_split`` (the retired reactive ``split``
    #: disposition) — along with the matching fields on
    #: ``BatchRunResult``/``BatchCollectResult`` in ``batch.py`` and
    #: ``RunSummaryContext.total_oversize_suppressed``/``total_oversize_split``
    #: in ``librarian.py``. ``oversize_page``/``oversize_split`` remain
    #: valid ``EscalationItem.conflict_type`` values for an already-archived
    #: block (:data:`athenaeum.tiers.OVERSIZE_ESCALATION_CONFLICT_TYPES`) —
    #: they are simply no longer produced or counted.
    oversize_log_demoted: int = 0
    #: Pages the Tier-3 write phase has written so far, also when it then failed.
    pages_written: int = 0
    #: Count of NEW entity writes this file's Tier-3 create phase produced
    #: whose ``type`` was outside declared ∪ ``KNOWN_TYPES`` and was
    #: therefore REFUSED by the write-boundary guard (issue athenaeum#1196,
    #: :func:`athenaeum.wiki_write_guard.guard_entity_write_type`) rather
    #: than written to ``wiki/``. Not counted in ``created`` — a refused
    #: entity was never applied. Surfaced as ``type_rejected=N`` in the run
    #: summary, mirroring the ``degraded``/``truncated`` convention above.
    type_rejected: int = 0
    #: Count of Tier-3 writes (new-entity create OR merge-into-existing)
    #: this file's Tier-3 write phase REFUSED because the rendered page
    #: violated an operator-declared per-type field constraint (issue
    #: athenaeum#1416, :func:`athenaeum.field_constraints.guard_entity_field_constraints`).
    #: A deployment with no ``wiki/_schema/field-constraints.md`` (or an
    #: empty one) always has this stay ``0`` — the guard is a fast no-op
    #: with nothing declared. Not counted in ``created``/``updated`` — a
    #: refused write is never applied to ``wiki/``, and the pre-existing
    #: page (for a refused merge) is left byte-for-byte unchanged. Surfaced
    #: as ``field_constraint_rejected=N`` in the run summary, mirroring the
    #: ``type_rejected`` convention above.
    field_constraint_rejected: int = 0
    #: Pages whose write was refused because it links to a page on a more
    #: private surface (athenaeum#2619); logged with both uids, never counted
    #: in ``created``/``updated``.
    store_link_rejected: int = 0
    #: Count of correspondent addresses this file's Tier-3 create phase
    #: recorded on a created person page's EXCLUDED contact record (issue
    #: athenaeum#1948). Almost always 0 or 1 per file: a conversation-summary
    #: note names one correspondent, and every other raw file names none, so
    #: this stays ``0`` for the overwhelming majority. Counts only an
    #: actual surface write (minted or classified) — a declined write
    #: (the address belongs to another entity, or the file created several
    #: person pages and none could be singled out) raises an
    #: ``EscalationItem`` instead and is NOT counted here, so this counter
    #: never reports an address that was not in fact written down.
    #: Surfaced as ``correspondent_contacts=N`` in the run summary.
    correspondent_contacts_recorded: int = 0
    #: Count of Tier-3 merge writes this file's write phase REFUSED because
    #: they targeted a person page OTHER than the correspondent the raw
    #: note's own frontmatter names, while the correspondent's own page
    #: received no write at all (issue athenaeum#1949 — the observed misroute:
    #: a silent drop plus an unrelated, uncited rewrite of another person's
    #: page). Stays ``0`` for every raw file that names no correspondent, and
    #: for one whose correspondent's page WAS also written — that is ordinary
    #: multi-person compilation, logged rather than refused. Not counted in
    #: ``updated``: a refused write never reaches disk and the pre-existing
    #: page is left byte-for-byte unchanged, same posture as
    #: ``field_constraint_rejected`` above. Surfaced as
    #: ``misrouted_prevented=N`` in the run summary.
    misrouted_updates_prevented: int = 0
    #: Writes refused because the target page lives on a ``read_only`` storage
    #: surface (athenaeum#2621). Each one also sets ``retain_raw`` so the raw
    #: intake file is kept, never consumed.
    read_only_refused: int = 0
    #: One decision per tier-0 person-registry hint candidate this file's
    #: consult surfaced (issue athenaeum#1866): ``(uid, tier, verdict)``.
    #: ``tier`` is ``"classify"`` when tier 2 never proposed a claim for the
    #: candidate (default) or dropped one before it reached tier 3
    #: (an invalid claim, an empty claim, or the fan-out cap), and
    #: ``"write_merge"`` when a proposed claim reached
    #: :func:`athenaeum.tiers.tier3_merge`. ``verdict`` is one of
    #: ``not_asserted`` / ``merged`` / ``citation_only`` /
    #: ``subject_mismatch`` / ``dropped``. Built by
    #: ``athenaeum.compile_file.process_one`` from the hint candidate set plus
    #: ``usage.person_hint_decisions`` (the write-merge stage's own
    #: out-param) — never a pass/fail signal for grading (see
    #: ``tests/evals/person_hint.py``, which reports it purely as
    #: attribution alongside the page-delta grade).
    person_hint_decisions: list[tuple[str, str, str]] = field(default_factory=list)
    #: True when a deterministic Tier-0 step (issue athenaeum#2609, Seer
    #: review on PR athenaeum#2639) positively matched and handled this raw
    #: file's content WITHOUT growing ``created``/``updated`` — a hard-bounce
    #: mark onto the PII/contacts excluded surface
    #: (``tier0_bounce_mark``, which always writes there regardless of
    #: ``created``/``updated``), or a ``tier0_handle_upsert`` /
    #: ``tier0_bounce_verdict_mark`` / ``tier0_do_not_email_mark`` call whose
    #: own existing-page lookup found NO new delta to write because the
    #: content was ALREADY reflected on disk (each logs its own "no-op").
    #: Default ``False``.
    #:
    #: Exists because the entity loop's drop-ledger predicate used to infer
    #: "dropped" from the bare ABSENCE of a create/update — which conflated
    #: "nothing happened to this content" with "something happened to it
    #: somewhere other than ``created``/``updated``". Both the bounce-mark
    #: write and a confirmed-already-applied no-op are the opposite of data
    #: loss: the first records new contact-surface state, the second proves
    #: the content is already captured. Neither should ever produce a drop
    #: row. This flag is the POSITIVE signal the predicate now consults
    #: (``not _entity_made_change and not result.handled_no_op``) instead of
    #: inferring from absence alone.
    handled_no_op: bool = False


# --- Schema loading ---


def parse_schema_list(text: str) -> list[str]:
    """Parse the values of a schema markdown table.

    Parses standard markdown tables, extracting the first cell from each
    data row. Header and separator rows are skipped. The file is read by
    :func:`athenaeum.storage.load_schema_list`.
    """
    lines = text.splitlines()
    values: list[str] = []
    # Collect separator row indices so we can skip headers
    separator_indices: set[int] = set()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("|") and all(c in "-| " for c in stripped):
            separator_indices.add(i)

    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        # Skip separator rows
        if i in separator_indices:
            continue
        # Skip header rows (the row immediately before a separator)
        if (i + 1) in separator_indices:
            continue
        cells = [c.strip() for c in stripped.split("|")]
        for cell in cells:
            if cell:
                values.append(cell)
                break
    return values


# --- Entity Index ---


class IndexEntry(NamedTuple):
    """One ``EntityIndex._by_name`` value: identity + type of an indexed key.

    ``uid`` and ``path`` are the original ``(uid_or_name, path)`` pair this
    index has always carried. ``type`` is new (issue athenaeum#1169): the page's
    ``type:`` frontmatter value (resolved via :func:`resolve_page_type`), so a
    matcher can gate on it without re-reading the page from disk.

    ``type`` is ``None`` when the page carries no ``type:`` frontmatter at
    all — an EXPLICIT sentinel, not an empty string, so a gate can branch on
    ``is None`` rather than an implicit falsy check. See
    :func:`athenaeum.tiers._passes_type_gate` for the KEPT-by-default policy
    this represents.

    Because ``NamedTuple`` subclasses ``tuple``, existing code that reads a
    ``_by_name`` value POSITIONALLY (``entry[0]`` for uid, ``entry[1]`` for
    path — e.g. :func:`athenaeum.reconcile`'s ``looked[1]``) keeps working
    unchanged, including against a plain ``(uid, path)`` 2-tuple poked
    directly into ``_by_name`` by tests that predate this issue — reading
    ``.type`` off one of those via ``getattr(entry, "type", None)`` degrades
    to "no type known" rather than raising.
    """

    uid: str
    path: Path
    type: str | None = None


#: Historical note (athenaeum#1597 AC1 follow-on): this used to withhold
#: ``type: person`` pages from :meth:`EntityIndex.items` — the raw-text
#: MENTION-matching surface :func:`athenaeum.tiers.tier1_programmatic_match`
#: walks (issue athenaeum#1183). That demotion is REMOVED. The operator
#: ruling that removed the tier-3 never-rewrite guard on athenaeum#1600
#: ("LLMs ... should be rewriting everything. There should be no
#: prohibition there.") also named the concrete cost of leaving this
#: withholding in place while the guard was gone: a raw mention of an
#: EXISTING person under a name/alias variant the tier-0 registry consult
#: (:func:`athenaeum.identity_resolution.resolve_person_mention`) does not
#: catch could no longer even be MATCHED by tier1 — since tier1 was the
#: only OTHER remaining path back to that page's uid — so it fell through
#: to tier2/tier3 as a brand-new entity and minted a SECOND page for
#: someone who already had one. That is exactly the defect a separate,
#: binding operator ruling names: "Thin type:source pages are BY DESIGN.
#: The defect is a second ENTITY page or an orphaned source page."
#:
#: MEASURED, not assumed, whether removing this demotion alone closes that
#: gap (athenaeum#1597's PR body has the full accounting): against the live
#: corpus's 305 stuck ``PersonNeverLLMRewriteError`` entries, 0 of 305
#: tier1-match a ``type: person`` page even with this demotion removed —
#: because every one of the 305 already failed the tier-0 consult's
#: EQUIVALENT literal-substring match over the SAME underlying data (that
#: is WHY each became a ``create`` action rather than an ``update`` in the
#: first place). Restoring this matching surface is still correct,
#: low-risk infrastructure — it is real, immediate coverage for any FUTURE
#: mention that matches an existing person's name/alias verbatim, and
#: fixes the theoretical case (a caller running the entity pipeline with no
#: person-registry consult at all). It does not, by itself, retroactively
#: fix the specific mismatch shape (a decorated/short-form mention against
#: a messy CRM-imported ``name:`` field with no clean alias) that produced
#: most of the 305 — see :func:`athenaeum.tiers.tier1_programmatic_match`'s
#: and :func:`athenaeum.identity_resolution.match_person_mentions`'s shared
#: literal-substring limitation, named in the PR body as a separate,
#: unscoped follow-up decision. :meth:`EntityIndex.lookup` (name/alias, one
#: specific name at a time), :meth:`EntityIndex.get_by_uid`,
#: :meth:`EntityIndex.has_entity_format`, ``__iter__``/``__len__`` were
#: never affected by the demotion and are unaffected by its removal either.


class PageIndexRecord(NamedTuple):
    """What :class:`EntityIndex` keeps about one wiki page.

    ``uid`` may be ``""`` (a named page with no ``uid:``); ``type`` is the
    :func:`resolve_page_type` result (``""`` when the page has none);
    ``aliases`` holds only the truthy entries, in frontmatter order. Small and
    JSON-friendly on purpose: :mod:`athenaeum.entity_index_cache` persists
    exactly these fields. ``folded_into`` is what a folded page says of where it went,
    ``""`` when it says nothing usable, and ``None`` for a page that is not folded.
    """

    uid: str
    name: str
    type: str
    aliases: tuple[str, ...]
    folded_into: str | None = None

    def meta(self) -> dict[str, object]:
        """The identity-only frontmatter view a cached index stores in ``_entities``."""
        meta: dict[str, object] = {"uid": self.uid, "name": self.name}
        if self.type:
            meta["type"] = self.type
        if self.aliases:
            meta["aliases"] = list(self.aliases)
        return meta


class AmbiguousPageUidError(ValueError):
    """One uid names pages on two different surfaces (athenaeum#2617).

    Loud and named on purpose: a read or an upsert that silently took the first
    match could update or return the wrong surface's page. ``uid`` is the
    colliding uid; ``locations`` maps each surface name to the page path found
    there.
    """

    def __init__(self, uid: str, locations: "dict[str, Path]") -> None:
        self.uid = uid
        self.locations = dict(locations)
        where = ", ".join(f"{surface}: {path}" for surface, path in self.locations.items())
        super().__init__(
            f"uid {uid!r} resolves to pages on more than one indexed surface ({where}); "
            "a uid must live on exactly one surface -- remove or re-uid one of them"
        )


def refuse_folder_as_store(function: str, store: object) -> None:
    """Raise ``TypeError`` when *store* is a folder (``str`` or path), not an open store.

    Here rather than in the storage package so :class:`EntityIndex` can call it too:
    this module may not import that package (athenaeum#4339).
    """
    if isinstance(store, (str, os.PathLike)):
        raise TypeError(
            f"{function}() takes an open StorageFacade, not {type(store).__name__} "
            f"{store!r}: open the knowledge root with athenaeum.storage.facade_for and "
            "pass the store (athenaeum#3919)"
        )


class EntityIndexLocator(Protocol):
    """What :class:`EntityIndex` needs from a page locator.

    The concrete locator, ``athenaeum.storage.PageLocator``, lives in the storage
    package, which this module must not import; ``athenaeum.storage.load_entity_index``
    builds one and hands it in.
    """

    WIKI_SURFACE: str
    wiki_root: Path
    surfaces: tuple[tuple[str, Path], ...]

    def iter_pages(self) -> "Iterator[tuple[str, Path]]": ...

    def surface_of(self, path: Path) -> str: ...

    def check_uid_unique(self, uid: str, existing: Path | None, new: Path) -> None: ...


#: Page types that are rebuilt whole from their sources and carry no uid: a note
#: written into one would be gone at the next build (athenaeum#4282).
GENERATED_PAGE_TYPES = frozenset({"auto-memory"})


class EntityIndex:
    """In-memory index of all wiki entities for name/alias lookup.

    Constructed empty from a *locator* (or from page records, see
    :meth:`from_page_records`); ``athenaeum.storage.load_entity_index`` is the
    function that reads the pages. It covers ``wiki/`` and any extra indexed
    surfaces the locator carries, and a uid held on two different surfaces
    raises :class:`AmbiguousPageUidError`.

    The index belongs to a store: :attr:`store` is the ``StorageFacade`` its pages live
    in and :attr:`location` names which of its wiki locations it indexes (``None``: the
    default wiki). ``store`` is typed ``Any`` because this module may not import the
    storage package, even for type checking (``tests/test_storage_loading.py``), and it
    is ``None`` for an index built from a bare folder, which cannot name its store
    (see ``athenaeum.storage.load_entity_index``). :meth:`wiki_directory` is the folder
    of the wiki for the callers that need one.
    """

    store: Any
    location: str | None

    def __init__(
        self,
        store: Any,
        locator: EntityIndexLocator,
        *,
        location: str | None = None,
    ) -> None:
        refuse_folder_as_store("EntityIndex", store)
        if not all(
            callable(getattr(locator, name, None))
            for name in ("iter_pages", "surface_of", "check_uid_unique")
        ):
            raise TypeError(
                "EntityIndex(store, locator) takes a page locator, not "
                f"{type(locator).__name__}; to index a store's wiki call "
                "athenaeum.storage.load_entity_index(store, surfaces, reader=...)"
            )
        self.store = store
        self.location = location
        self.locator = locator
        self._by_name: dict[str, IndexEntry] = {}
        self._entities: dict[str, dict] = {}
        #: The run's name-vector cache for the create-name gate (athenaeum#4190);
        #: whoever owns the run sets it, else the gate makes a memory-only one.
        self.name_vectors: Any = None
        self._uid_also: dict[str, list[Path]] = {}
        self._by_uid: dict[str, Path] = {}
        # Who carries each name or alias, and the keys a page with no uid carries.
        self._pages_named: dict[str, set[Path]] = {}
        self._uidless_keys: set[str] = set()
        self._entity_format_paths: set[Path] = set()
        #: The uid of each page an update can be written to, ``""`` for one without.
        self._page_uids: dict[Path, str] = {}
        #: What each folded page says of where it went (athenaeum#4598).
        self._folded: dict[Path, str] = {}
        #: The pages by file name, whole and without the uid. Made when a fold is followed.
        self._by_stem: dict[str, list[Path]] = {}
        self._by_short_stem: dict[str, list[Path]] = {}

    def wiki_directory(self) -> Path:
        """The folder of the wiki this index covers, for a caller that needs a path.

        The store's wiki folder at :attr:`location`; for an index built from a bare
        folder (no store, see :func:`athenaeum.storage.load_entity_index`) the folder
        its locator walks.
        """
        if self.store is None:
            return self.locator.wiki_root
        folder: Path = self.store.directory("wiki", location=self.location)
        return folder

    #: The frontmatter keys THIS CLASS's own consumers of ``meta`` look at
    #: (:meth:`pages_of_type`, the sole reader of ``_entities``, plus
    #: :func:`resolve_page_type`'s ``metadata.type`` fallback). Issue
    #: athenaeum#2178: this is exactly the reduced shape
    #: :meth:`PageIndexRecord.meta` already reconstructs for the cached-index
    #: path -- selecting just these keys at parse time changes nothing
    #: EntityIndex itself observes, cached or not.
    #:
    #: NOT a safe default for :meth:`read_page_record` in general:
    #: :func:`athenaeum.contact_record_repair._read_wiki_facts` (among other
    #: direct callers) unpacks the same ``(record, meta)`` return and reads
    #: ``meta`` keys OUTSIDE this set -- which is why
    #: :meth:`read_page_record`'s own *keys* parameter defaults to ``None``
    #: (full parse) rather than to this constant. Only a caller that has
    #: checked its OWN ``meta`` usage against this set may pass it.
    _INDEX_KEYS = frozenset(
        {"uid", "name", "type", "metadata", "aliases", "status", FOLDED_INTO_FIELD}
    )

    @staticmethod
    def read_page_record(
        fpath: Path, *, reader: ContentReader, keys: "frozenset[str] | None" = None
    ) -> "tuple[PageIndexRecord, dict] | None":
        """Read one wiki page into the facts this index keeps about it.

        Returns ``(record, meta)``, or ``None`` when the page contributes
        nothing to the index (unreadable, no frontmatter, or no ``name:``).
        This is the ONE place the per-page indexing rules live: the full
        ``athenaeum.storage.load_entity_index`` scan, the persisted cache in
        :mod:`athenaeum.entity_index_cache`, AND several other direct callers
        (:mod:`athenaeum.contact_record_repair`, :mod:`athenaeum.decay_sweep`,
        :mod:`athenaeum.identity_resolution`) all call it, so a page is
        indexed identically whichever path built the index.

        *reader* (athenaeum#3486) is required and has no default: it is where the
        page's bytes come from. A page it cannot find, or whose bytes are not UTF-8,
        contributes nothing; a store *refusal* (a ``PermissionError``) raises
        :class:`PageReadRefusedError` naming the page, so the build stops rather
        than indexing a partial wiki.

        *keys* (issue athenaeum#2178) is opt-in PER CALLER, never a default
        this method chooses for you: ``None`` (the default) parses the FULL
        frontmatter via :func:`parse_frontmatter`, identical to this
        function's behavior before athenaeum#2178 -- the only safe choice for a
        caller unpacking ``meta`` for keys not already audited against a
        selective set. Passing a *keys* frozenset switches to
        :func:`parse_frontmatter_selective` scoped to exactly those keys,
        skipping constructor cost for the rest of the page's frontmatter --
        correct ONLY for a caller that has verified it never reads a ``meta``
        key outside *keys* (see :data:`_INDEX_KEYS`'s docstring for the
        caller that got this wrong first).
        """
        try:
            text = decode_text(reader.read(fpath))
        except PermissionError as exc:
            # A refusal is a fault, never an unreadable page: skipping it would
            # leave the page out of the index and let intake duplicate it.
            raise PageReadRefusedError(fpath, exc) from exc
        except (OSError, UnicodeDecodeError):
            return None
        if keys is None:
            meta, _ = parse_frontmatter(text)
        else:
            meta, _ = parse_frontmatter_selective(text, keys)
        if not meta:
            return None

        uid_raw = meta.get("uid", "")
        name_raw = meta.get("name", "")
        if not name_raw:
            return None
        uid_raw, aliases = identity_of(fpath, meta)
        # meta is dict[str, object] (arbitrary YAML-scalar values), but
        # uid/name are coerced to str at the frontmatter boundary (see
        # parse_frontmatter's identity-field coercion) — narrow here.
        assert isinstance(uid_raw, str)
        assert isinstance(name_raw, str)

        # Issue athenaeum#1169: carry the page's type through the index.
        # resolve_page_type is the single canonical precedence resolver
        # (top-level `type:` first, `metadata.type` fallback, else "") —
        # reused here rather than reading meta["type"] directly so this
        # index agrees with athenaeum.search / athenaeum.entity_schema on what a
        # page's type IS. "" (no type: found) is normalized to the
        # explicit IndexEntry.type=None sentinel in _apply_record.
        page_type = resolve_page_type(meta)

        folded_into = tombstone_target(meta)
        if folded_into is None and meta.get("status") == TOMBSTONE_STATUS:
            folded_into = ""
        record = PageIndexRecord(uid_raw, name_raw, page_type, tuple(aliases), folded_into)
        return record, meta

    def _apply_record(self, fpath: Path, record: "PageIndexRecord", meta: dict) -> None:
        """Index one page's :class:`PageIndexRecord` (last write wins per key)."""
        uid = record.uid
        name = record.name
        entry_type = record.type if record.type else None

        if record.folded_into is not None:
            self._folded[fpath] = record.folded_into
        if entry_type not in GENERATED_PAGE_TYPES:
            self._page_uids[fpath] = uid

        entry = IndexEntry(uid or name, fpath, entry_type)
        self._set_name_key(name.lower(), entry, uidless=not uid)
        if uid:
            previous = self._by_uid.get(uid)
            self.locator.check_uid_unique(uid, previous, fpath)
            if previous is not None and previous != fpath:
                self._uid_also.setdefault(uid, []).append(previous)
            self._entities[uid] = meta
            self._by_uid[uid] = fpath
            self._entity_format_paths.add(fpath)

        for alias in record.aliases:
            self._set_name_key(alias.lower(), entry, uidless=not uid)

    def _set_name_key(self, key: str, entry: "IndexEntry", *, uidless: bool) -> None:
        """Register a name/alias key, last write wins -- except across surfaces.

        athenaeum#2617: a page on an extra indexed surface never displaces a
        ``wiki/`` page that already holds the same name or alias, so adding a
        surface cannot silently re-route an existing name lookup (or a
        structured upsert's target) away from the wiki. With no surfaces this
        is exactly the historical last-write-wins assignment.

        athenaeum#4282: a generated page never displaces another page, and a key
        that several pages carry, one of them with no uid, gets the key itself
        as its id, which :meth:`get_by_uid` answers for no page: whichever was
        read last would otherwise be a guess.

        athenaeum#4598: nor does a folded page displace one that is not folded.
        """
        existing = self._by_name.get(key)
        if entry.type in GENERATED_PAGE_TYPES:
            if existing is None or existing.type in GENERATED_PAGE_TYPES:
                self._by_name[key] = entry
            return
        if (
            self.locator.surfaces
            and existing is not None
            and self.locator.surface_of(existing.path) == self.locator.WIKI_SURFACE
            and self.locator.surface_of(entry.path) != self.locator.WIKI_SURFACE
        ):
            return  # athenaeum#2617: nothing on a surface changes what the wiki holds
        self._pages_named.setdefault(key, set()).add(entry.path)
        if uidless:
            self._uidless_keys.add(key)
        if key in self._uidless_keys and len(self._pages_named[key]) > 1:
            entry = IndexEntry(key, entry.path, entry.type)
        elif (
            entry.path in self._folded
            and existing is not None
            and existing.type not in GENERATED_PAGE_TYPES
            and existing.path not in self._folded
        ):
            return
        self._by_name[key] = entry

    @classmethod
    def from_page_records(
        cls,
        store: Any,
        records: "Iterable[tuple[Path, PageIndexRecord]]",
        locator: EntityIndexLocator,
        *,
        location: str | None = None,
    ) -> "EntityIndex":
        """Build an index from already-extracted page records, without a scan.

        *records* must be in the same order ``load_entity_index`` visits pages
        (sorted path order): name/alias keys are last-write-wins, so order is
        part of the result. ``_entities`` holds :meth:`PageIndexRecord.meta`
        (identity fields only) rather than the page's full frontmatter —
        enough for every reader of it (:meth:`pages_of_type`), and the same
        reduced shape :meth:`register` already stores.
        """
        index = cls(store, locator, location=location)
        for fpath, record in records:
            index._apply_record(fpath, record, record.meta())
        return index

    def lookup(self, name: str) -> IndexEntry | None:
        """Look up by name or alias (case-insensitive).

        Returns an :class:`IndexEntry` (``.uid``/``.path``/``.type``, and
        still positionally ``(uid_or_name, path, type)`` since it is a
        tuple) or ``None``.
        """
        return self._by_name.get(name.lower())

    def pages_called(self, name: str) -> dict[Path, str]:
        """The uid of every page with *name* as its name or alias, ``""`` for a page without
        one. :meth:`lookup` gives one page, whatever their number."""
        found = self.lookup(name)
        paths = self._pages_named.get(name.lower(), set()) or ({found.path} if found else set())
        uids = {path: uid for uid, path in self._by_uid.items() if path in paths}
        for uid, others in self._uid_also.items():  # the page of a uid is the one it gives
            paths = {self._by_uid[uid] if path in others else path for path in paths}
            uids.setdefault(self._by_uid[uid], uid)
        return {path: uids.get(path, "") for path in sorted(paths)}

    def get_by_uid(self, uid: str) -> Path | None:
        """Look up entity file path by UID. Returns None if not found."""
        return self._by_uid.get(uid)

    def type_of(self, uid: str | None) -> str:
        """The ``type`` of the indexed page *uid*, or ``""``."""
        return str(self._entities.get(uid or "", {}).get("type") or "")

    def page_for_update(self, uid: str) -> Path | None:
        """The page an update of *uid* is written to, or ``None``.

        athenaeum#4282: as :meth:`get_by_uid`, and also the one page with no uid
        that is indexed under that name, which is the id :meth:`lookup` gives for
        it. With a second page of that name there is no telling which is meant,
        so neither is. A generated page takes no update. Only the writing of an
        update asks this; every other caller wants a uid.

        athenaeum#4598: an update of a folded page is one of the page it was folded
        into. ``None`` when that page cannot be told.
        """
        found = self._by_uid.get(uid)
        if found is not None:
            return self._after_folds(found)
        entry = self._by_name.get(uid.lower())
        if entry is None or entry.uid != uid or entry.type in GENERATED_PAGE_TYPES:
            return None
        pages = {self._after_folds(path) for path in self._pages_named.get(uid.lower(), ())}
        return pages.pop() if len(pages) == 1 else None

    def uid_for_update(self, uid: str) -> str:
        """The uid of the page an update of *uid* is written to, or *uid* when it has none
        or cannot be told (athenaeum#4598)."""
        page = self.page_for_update(uid)
        return uid if page is None else self._page_uids.get(page) or uid

    def _after_folds(self, page: Path) -> Path | None:
        """*page*, or the page that its folds end at; ``None`` when they end at none."""
        seen: set[Path] = set()
        current: Path | None = page
        while current is not None and current in self._folded:
            if current in seen:
                return None
            seen.add(current)
            current = self._folded_to(current)
        return current

    def _add_stem(self, page: Path, uid: str) -> None:
        self._by_stem.setdefault(page.stem, []).append(page)
        if uid and page.stem.startswith(f"{uid}-"):
            self._by_short_stem.setdefault(page.stem[len(uid) + 1 :], []).append(page)

    def _folded_to(self, page: Path) -> Path | None:
        """The one page that ``folded_into`` of *page* names: by uid, by file name, or by
        the file name without the uid, as older folds wrote it."""
        named = self._folded[page].strip()
        by_uid = self._by_uid.get(named)
        if by_uid is not None and by_uid != page:
            return by_uid if by_uid in self._page_uids else None
        if not self._by_stem:
            for path, uid in self._page_uids.items():
                self._add_stem(path, uid)
        found = [other for other in self._by_stem.get(named, ()) if other != page]
        if not found:
            short = self._by_short_stem.get(slugify(named), ())
            found = [other for other in short if other != page]
        live = [other for other in found if other not in self._folded]
        found = live or found
        return found[0] if len(found) == 1 else None

    def pages_by_uid(self, uid: str) -> list[Path]:
        """Every indexed page carrying *uid*, in path order."""
        current = self._by_uid.get(uid)
        if current is None:
            return []
        return sorted({current, *self._uid_also.get(uid, ())})

    def uid_pages(self) -> list[tuple[str, str, Path]]:
        """``(uid, name, path)`` of every indexed entity page."""
        return [
            (uid, str(self._entities.get(uid, {}).get("name", "") or ""), path)
            for uid, path in self._by_uid.items()
        ]

    def has_entity_format(self, path: Path) -> bool:
        """Check if a wiki page uses the full entity template format (has uid field)."""
        return path in self._entity_format_paths

    def register(self, entity: WikiEntity, *, root: Path | None = None) -> None:
        """Add a newly created entity to the index.

        *root* is the directory the page was written to when that is not the
        wiki (a per-type surface, athenaeum#2618).
        """
        key = entity.name.lower()
        path = (root or self.wiki_directory()) / entity.filename
        self._by_name[key] = IndexEntry(entity.uid, path, entity.type or None)
        self._entities[entity.uid] = {
            "uid": entity.uid,
            "type": entity.type,
            "name": entity.name,
        }
        self._by_uid[entity.uid] = path
        if self._by_stem and path not in self._page_uids:
            self._add_stem(path, entity.uid)
        self._page_uids[path] = entity.uid
        for carried in (entity.name, *entity.aliases):
            if carried:
                self._pages_named.setdefault(carried.lower(), set()).add(path)
        self._entity_format_paths.add(path)
        for alias in entity.aliases:
            if alias:
                self._by_name[alias.lower()] = IndexEntry(entity.uid, path, entity.type or None)

    def __len__(self) -> int:
        """Number of unique name/alias keys indexed."""
        return len(self._by_name)

    def items(self) -> "Iterator[tuple[str, IndexEntry]]":
        """Iterate over ``(name_or_alias_key, IndexEntry(uid, path, type))``
        pairs for every key eligible for NAME/ALIAS matching.

        Replaces direct access to ``_by_name`` from callers that need to
        walk the index (e.g. tier-based scans) — :func:`athenaeum.tiers.
        tier1_programmatic_match` is, deliberately, the ONLY caller (see its
        module-level import).

        Issue athenaeum#1597 AC1 follow-on: `type: person` pages used to be
        withheld here (issue athenaeum#1183's since-removed
        ``DEMOTED_NAME_MATCH_TYPES`` — see that name's historical-note
        comment above for why). They are no longer withheld: every indexed
        key, regardless of type, is yielded. Returns a generator, not a
        live view of ``_by_name`` — do not mutate the index while
        iterating.
        """
        yield from self._by_name.items()

    def __iter__(self) -> "Iterator[str]":
        """Iterate over indexed name/alias keys."""
        return iter(self._by_name)

    def pages_of_type(self, entity_type: str) -> "Iterator[tuple[str, str, Path]]":
        """Yield ``(uid, name, path)`` for every indexed page whose resolved
        type matches *entity_type* (case-insensitively).

        Issue athenaeum#1615: the candidate pool for
        :func:`athenaeum.entity_resolution.resolve_same_subject`'s embedding
        stage — deliberately type-scoped by the CALLER via this method,
        mirroring :func:`athenaeum.tiers.validate_create_name`'s existing
        type-scoping rule (a ``type: project`` page and a ``type: person``
        page may legitimately share a name; a candidate pool that ignored
        type would wrongly compare them). Walks ``self._entities`` (one
        entry per UID, populated only for pages that carry a ``uid:``) once,
        not ``_by_name`` — so a page's aliases never yield duplicate
        candidates the way iterating ``items()`` would.
        """
        entity_type_norm = entity_type.strip().lower()
        for uid, meta in self._entities.items():
            page_type = resolve_page_type(meta)
            if page_type and page_type.strip().lower() == entity_type_norm:
                name = meta.get("name", "")
                if isinstance(name, str) and name:
                    path = self._by_uid.get(uid)
                    if path is not None:
                        yield uid, name, path


@dataclass(frozen=True)
class StructuredUpsertSpec:
    """One entity type's resolved ``librarian.structured_upsert.<type>`` entry.

    Pure data, no behaviour: :mod:`athenaeum.structured_upsert` interprets it.
    ``sections`` is the canonical H2 order; ``replace_sections`` and
    ``append_sections`` hold casefolded names that are a subset of it (a
    section in neither is only ever inserted when absent). ``drop_sections``
    pairs a casefolded trigger-section set with a casefolded drop-section set:
    when the raw carries non-empty content for ANY trigger section, EVERY drop
    section is removed from the page outright (not merely left stale) --
    unlike ``replace_sections``/``append_sections``, a drop section need not
    be listed in ``sections`` at all, since it is naming an OLD layout being
    retired, not a destination the new layout still writes to. ``ordered_keys``
    pairs a frontmatter key with its rank-ordered value list (lowest to
    highest); a value never moves down.
    """

    sections: tuple[str, ...] = ()
    replace_sections: frozenset[str] = frozenset()
    append_sections: frozenset[str] = frozenset()
    drop_sections: tuple[tuple[frozenset[str], frozenset[str]], ...] = ()
    union_keys: tuple[str, ...] = ()
    set_keys: tuple[str, ...] = ()
    ordered_keys: tuple[tuple[str, tuple[str, ...]], ...] = ()
    keep_keys: tuple[str, ...] = ()
