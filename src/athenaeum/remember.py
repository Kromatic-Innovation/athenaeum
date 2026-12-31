# SPDX-License-Identifier: Apache-2.0
"""Remember: write one note to raw intake.

The function behind the ``remember`` MCP tool, which ``athenaeum test-mcp`` also calls
(athenaeum#3347). The MCP server (:mod:`athenaeum.mcp_server`) and
:mod:`athenaeum._cmd_query` call in here; this module imports neither. It establishes no
caller: :func:`remember_write` is handed the store its surface opened.

Layering: tier 6 routines.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from athenaeum import storage
from athenaeum.models import (
    coerce_bucket,
    note_blocks,
    parse_access,
    parse_frontmatter,
    render_frontmatter,
    validity_bound_str,
)
from athenaeum.page_labels import Labels, may_join, names_label, unordered_rule
from athenaeum.provenance import resolve_remember_extras, resolve_remember_sources
from athenaeum.recall_service import failure_detail, required_store
from athenaeum.screening import more_restrictive, note_access
from athenaeum.storage import local, write_raw_intake
from athenaeum.stricter_note import label_rule

log = logging.getLogger(__name__)

# Default wiki-level source stamped onto remember() writes when the caller
# does not supply ``sources``. ``claude:inferred`` is intentionally
# distinct from any session-id format so downstream provenance audits
# can surface "agent never declared a source" as a first-class signal.
#
# KEEP THIS SCALAR BYTE-IDENTICAL: ``repair._DEFAULTED_INFERRED_SOURCE``
# matches it exactly to select ``repair --backfill-sources`` candidates
# (issue athenaeum#328). Issue athenaeum#2148 adds `model`/`originSessionId`
# alongside this default (see ``_default_inferred_extras`` below) without
# touching the scalar itself.
DEFAULT_INFERRED_SOURCE = "claude:inferred"


#: Capped tail-read size (bytes) when resolving the model id from a session
#: transcript for the ``claude:inferred`` default (issue athenaeum#2148). The
#: newest assistant turn's ``message.model`` is almost always within the last
#: few KB of a transcript; this bound keeps a long-lived session's lookup
#: O(1) rather than O(transcript size).
_INFERRED_MODEL_TAIL_READ_BYTES = 256 * 1024


def _tail_read_text(transcript: Any, max_bytes: int) -> str:
    """Read at most the LAST ``max_bytes`` of the *transcript* file, decoded permissively.

    *transcript* is a read-only host file (``local.HostDir.file``). Used only by
    :func:`_newest_assistant_model` below -- a transcript line split by the seek
    boundary is simply dropped by ``splitlines()``, which is fine here: the goal is
    the newest COMPLETE record, not every byte. Returns ``""`` on any read error
    (missing file, permission error) -- this is a best-effort lookup, never a hard
    dependency of ``remember()``.
    """
    try:
        raw, _mid_file = transcript.read_tail(max_bytes)
    except OSError:
        return ""
    return raw.decode("utf-8", errors="replace")


def _newest_assistant_model(session_id: str) -> str:
    """Best-effort model-id for the newest assistant turn of *session_id*.

    Issue athenaeum#2148 rung 2 of the ``claude:inferred`` default's model
    lookup (rung 1 is the ``ANTHROPIC_MODEL`` env var; rung 3 is the honest
    ``"unknown"`` fallback -- see :func:`_resolve_inferred_model`). Reads
    only the LAST :data:`_INFERRED_MODEL_TAIL_READ_BYTES` of
    ``<projects_root>/*/<session_id>.jsonl`` -- a capped TAIL read, not a
    full transcript scan, so a long-lived session costs this lookup a
    bounded amount of I/O rather than O(transcript size). Returns ``""``
    when there is no session id, no matching transcript, no assistant
    record in the tail window, or a read error -- callers fall back to
    ``"unknown"``.
    """
    if not session_id:
        return ""
    from athenaeum.transcript_verify import default_projects_root

    projects = local.host_dir("claude_projects", root=default_projects_root())
    try:
        candidates = projects.find(f"*/{session_id}.jsonl")
    except (OSError, local.LocalRefusal):
        # An id that is not a plain file-name part (the session id comes from the
        # hook's payload) names no transcript.
        return ""
    if not candidates:
        return ""
    text = _tail_read_text(projects.file(candidates[0]), _INFERRED_MODEL_TAIL_READ_BYTES)
    newest = ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("type") != "assistant":
            continue
        message = record.get("message")
        model = message.get("model") if isinstance(message, dict) else None
        if isinstance(model, str) and model.strip():
            # Lines are chronological within the file; keep overwriting so
            # the LAST (newest) assistant record in the tail window wins.
            newest = model.strip()
    return newest


def _resolve_inferred_model(session_id: str) -> str:
    """Model-id to stamp on a ``claude:inferred`` default (issue athenaeum#2148).

    Precedence: ``ANTHROPIC_MODEL`` env var, then the newest assistant
    turn's model from *session_id*'s own transcript (capped tail read via
    :func:`_newest_assistant_model`), then the honest ``"unknown"``.
    """
    env_model = os.environ.get("ANTHROPIC_MODEL")
    if env_model and env_model.strip():
        return env_model.strip()
    return _newest_assistant_model(session_id) or "unknown"


def _resolve_inferred_session_id() -> str:
    """Session id to stamp on a ``claude:inferred`` default, or ``""``.

    Reads ``CLAUDE_CODE_SESSION_ID`` directly (issue athenaeum#2148) --
    verified present in the MCP server process env under the stdio
    transport, where one server process serves one session. Deliberately
    does NOT fall back to ``push_metrics.resolve_session_id()``'s wider
    ``CLAUDE_SESSION_ID`` alias (issue athenaeum#734): under an HTTP or
    shared server the environment is wrong for THIS purpose (attributing a
    default to the session that triggered it), and stamping nothing is the
    honest answer there, not a guess from a looser signal. Returns ``""`` —
    never stamp a session -- when the variable is unset or empty.
    """
    value = os.environ.get("CLAUDE_CODE_SESSION_ID")
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _default_inferred_extras(
    content: str, *, stamp_env_provenance: bool = True
) -> dict:
    """Extras to inject alongside the ``claude:inferred`` default (issue athenaeum#2148).

    Stamps ``model`` and ``originSessionId`` — the two fields the
    ``model-prior:<model-id>`` / ``agent-observed:<model>:<session-ref>``
    tiers already carry, which a bare ``claude:inferred`` default
    previously recorded neither of. Never overrides a value the caller
    already declared in *content*'s own frontmatter: parsed BEFORE
    ``_inject_provenance_frontmatter`` applies these as an end-of-block
    merge, which would otherwise clobber a caller-supplied ``model:`` /
    ``originSessionId:`` that arrived pre-stamped in the markdown body.

    **``stamp_env_provenance=False`` stamps NEITHER (issue athenaeum#2385).**
    Both values are read from this PROCESS's environment —
    :func:`_resolve_inferred_session_id` from ``CLAUDE_CODE_SESSION_ID``, and
    :func:`_resolve_inferred_model` from ``ANTHROPIC_MODEL`` with that
    session's transcript as a fallback. Under stdio that environment
    describes the one conversation being served, which is the whole point of
    athenaeum#2148. Under ``--transport http`` it describes the shell the
    operator started the server in, so a remote host's note would be stamped
    with a specific, real, WRONG session id and model — a worse provenance
    lie than the bare scalar, because it names an identifiable session rather
    than merely guessing a vendor. Omitting the keys is the honest answer: an
    absent key already means "provenance unknown" throughout
    ``docs/design/provenance-shape.md``, whereas a present one asserts
    something. Note this is NOT the gate athenaeum#2148 already had — that
    one declines only ``push_metrics.resolve_session_id()``'s wider
    ``CLAUDE_SESSION_ID`` alias, and still reads ``CLAUDE_CODE_SESSION_ID``
    on every transport.
    """
    existing_meta, _ = parse_frontmatter(content)
    extras: dict = {}
    if not stamp_env_provenance:
        return extras
    session_id = _resolve_inferred_session_id()
    if session_id and not existing_meta.get("originSessionId"):
        extras["originSessionId"] = session_id
    if not existing_meta.get("model"):
        extras["model"] = _resolve_inferred_model(session_id)
    return extras
_MAX_CONTENT_BYTES = 10 * 1024 * 1024  # 10 MB


def remember_write(
    store: storage.StorageFacade,
    content: str,
    source: str = "claude-session",
    *,
    wiki_location: str | None = None,
    sources: str | dict | None = None,
    screening: dict | None = None,
    bucket: str | None = None,
    valid_until: str | None = None,
    inferred_source: str = DEFAULT_INFERRED_SOURCE,
    stamp_env_provenance: bool = True,
    explicit_request: bool = False,
    audit_transport: str = "stdio",
    as_operator: Callable[[], AbstractContextManager[Any]] | None = None,
    config: dict | None = None,
) -> str:
    """Save a piece of knowledge to the raw intake directory.

    Args:
        store: The open store of the knowledge root. The raw file lands in its raw
            intake tree. A path raises :class:`TypeError`.
        content: Markdown body. May already contain a YAML frontmatter
            block — in that case provenance keys merge into it. If no
            frontmatter is present, one is prepended.
        source: SESSION identifier (legacy parameter name). Used to pick
            the ``raw/<session>/`` subdirectory the file lands in.
            **Not** the per-claim provenance source — see ``sources``.
        wiki_location: The location of *store* that holds the wiki, for the
            path-traversal guard and the override audit. ``None`` is its default wiki.
        sources: Per-claim provenance (issue athenaeum#90, design-lock §4 in
            ``docs/design/provenance-shape.md``). Three accepted shapes:

            1. Scalar ``str`` of form ``"<type>:<ref>"`` (e.g.
               ``"api:apollo:2026-05-09"``) — applied as the wiki-level
               ``source`` default for every field.
            2. ``{"_source": <scalar-or-structured>}`` — wiki-level
               default, structured form preserves
               ``ts``/``confidence``/``notes``. Example::

                   {"_source": {"type": "api", "ref": "apollo:2026-05-09",
                                "confidence": 0.9}}

            3. ``{"_field_sources": {<field>: <source>, ...}}`` — per-field
               attribution. Each value is a scalar or structured source.
               Example::

                   {"_field_sources": {"current_title": "api:apollo:2026-05-09",
                                       "linkedin_url":  "linkedin:alice"}}

            4. Channel-split extras (issue athenaeum#326) — the dict form may
               include any of these wrapper keys alongside ``_source`` /
               ``_field_sources``, and each is stamped as the matching
               frontmatter key on the raw file:

               * ``_source_type`` → coarse channel classification, one
                 of :data:`athenaeum.models.SOURCE_TYPES`
                 (``user-stated`` / ``agent-observed`` / ``external`` /
                 ``document`` / ``inferred`` / ``model-prior``). Read-side
                 fail-open via ``coerce_source_type``.
               * ``_source_ref`` → ULTIMATE reference (session-id+turn,
                 URL, or document path). NEVER a raw ``auto-memory/...``
                 filename — the read side rejects those.
               * ``_model`` → model-id string for AI-attributed
                 channels (``agent-observed`` / ``inferred`` /
                 ``model-prior``). Optional; when set, downstream
                 audits can trace a stale claim to a specific
                 model cutoff.
               * ``_on_behalf_of`` → W3C PROV ``actedOnBehalfOf``
                 principal name — the responsible human when a model
                 asserted on their behalf.
               * ``_asserter`` → IdP-compatible identity block for
                 ``user-stated`` claims (see
                 ``docs/design/provenance-shape.md`` §10). Keyed on
                 (``iss``, ``sub``) with a Microsoft Entra
                 (``entra_tid``, ``entra_oid``) branch. ``email`` is
                 display-only — an email change does NOT orphan the
                 identity.

            ``None`` (default) — stamps ``source: claude:inferred`` and
            emits a server-side warning.

            BREAKING (issue athenaeum#96): the previous bare-dict heuristic that
            inspected ``{type, ref}`` keys is REMOVED. Bare dicts without
            the ``_source`` / ``_field_sources`` wrapper raise
            ``ValueError``. The pathological case (fields literally named
            ``type`` / ``ref``) is now safe via
            ``{"_field_sources": {"type": ..., "ref": ...}}``.

            NOTE: this ``sources`` argument is DIFFERENT from the
            ``sources:`` frontmatter list used by cluster-merge in
            ``athenaeum.merge`` (which is a list of cluster-member uids
            being merged). They share a name for historical reasons; do
            not conflate them.
        bucket: Optional decay classification (issue athenaeum#904) — one of
            ``athenaeum.models.MEMORY_BUCKETS`` (``daily`` / ``weekly`` /
            ``durable``). Rejected at this boundary (an ``Error:`` string,
            not a silent coercion) when set to anything else. ``None``
            (default) writes no ``bucket:`` at all — unset behaves exactly
            as it did before this parameter existed.
        valid_until: Optional SUGGESTED validity end date (``YYYY-MM-DD``,
            issue athenaeum#904). A SUGGESTION, not authoritative: the existing
            athenaeum#308 ``valid_from``/``valid_until`` semantics remain the source
            of truth, so downstream compile/correction only fills this in
            when the target does not already carry an explicit
            ``valid_until`` — it never overrides one. Malformed input is
            fail-open here (dropped, matching every other ``valid_until``
            reader/writer in this codebase — see ``models._coerce_iso_date``),
            not rejected like ``bucket``.
        inferred_source: The wiki-level ``source`` scalar to stamp when
            ``sources`` is omitted (issue athenaeum#2385). Defaults to
            :data:`DEFAULT_INFERRED_SOURCE`, so every pre-existing caller —
            the CLI, the tests, a stdio server — is byte-identical. The MCP
            ``remember`` tool passes its server's
            :attr:`~athenaeum.mcp_server.TransportDefaults.inferred_source`, which is how a write
            arriving over ``--transport http`` is stamped
            ``remote:inferred`` instead of claiming to be a
            Claude inference. A parameter rather than a module-level branch
            because this function has no idea what transport it is under and
            should not grow one.
        stamp_env_provenance: Whether the ``sources``-omitted default may also
            stamp ``model`` / ``originSessionId`` read from this process's
            environment (issue athenaeum#2148, gated by athenaeum#2385) — see
            :func:`_default_inferred_extras`. Travels with *inferred_source*:
            the MCP ``remember`` tool passes both out of the same
            :class:`~athenaeum.mcp_server.TransportDefaults`, so the two cannot diverge, and both
            default to the stdio answer for every other caller.
        explicit_request: Issue athenaeum#2646 — the human explicitly asked to
            remember this content. Stamps ``explicit_remember: true`` in the
            raw's frontmatter, which the relevance gate honours: the fact is
            never dropped by a ``never`` rule.
        audit_transport: Client transport (``stdio`` / ``http``) recorded in
            the override audit record. This function does not branch on it.
        as_operator: Opens a block in which the engine acts as the operator. Used
            only to audit an override for a sender who may write and not read; the
            surface builds it, because this module establishes no caller. ``None``
            (the default) refuses such a note instead of saving it unaudited.

    Value routing / discard (athenaeum#3175): after the access-label screen and
    before the raw is written, the body and the declared frontmatter fields are
    screened with the same rules the compile run applies
    (:func:`athenaeum.storage.value_routing.screen_note_for_intake`). A routed value
    goes to its vault first and the raw carries a pointer; a discarded value is
    replaced by the fixed marker. A vault failure returns an ``Error:`` string and
    writes nothing. *config* and the store's knowledge root say which rules; with none
    that apply the raw is byte-identical to what was written before.

    When the final raw
    carries the explicit-remember marker (stamped by *explicit_request* or
    already in *content*'s own frontmatter) AND a ``never`` rule matches it, one ``override`` audit
    record is appended BEFORE the raw is written; if that append fails the
    write is refused (an override never goes unaudited). A missing or
    invalid policy file is a no-op.

    Returns:
        Confirmation message with the file path, or an error string.
    """
    store = required_store(store, "remember_write")
    raw_path = store.directory("raw")
    wiki_path = store.directory("wiki", location=wiki_location)
    store_root = store.directory()
    if len(content.encode("utf-8", errors="replace")) > _MAX_CONTENT_BYTES:
        return f"Error: content exceeds {_MAX_CONTENT_BYTES // (1024 * 1024)} MB limit."

    # Issue athenaeum#904 (AC1): boundary-validate `bucket` before touching the
    # filesystem — same "reject early" discipline the `sources` validation
    # below already follows.
    try:
        coerced_bucket = coerce_bucket(bucket)
    except ValueError as exc:
        return f"Error: invalid `bucket`: {exc}"

    # Validate the per-claim provenance shape early so a malformed
    # ``sources`` argument is rejected before we touch the filesystem.
    try:
        if sources is None:
            wiki_source: str | dict | None = inferred_source
            field_sources_map: dict | None = None
            # Issue athenaeum#2148: stamp `model` + `originSessionId` alongside
            # the defaulted scalar so a `claude:inferred` write records WHICH
            # model inferred it and in WHICH session, without touching the
            # scalar itself (see the KEEP THIS SCALAR BYTE-IDENTICAL note on
            # `DEFAULT_INFERRED_SOURCE` above).
            extras: dict = _default_inferred_extras(
                content, stamp_env_provenance=stamp_env_provenance
            )
            log.warning(
                "remember(): no `sources` supplied; defaulting "
                "wiki-level source to %r. Caller should declare a "
                "source on every write (issue athenaeum#90).",
                inferred_source,
            )
        else:
            wiki_source, field_sources_map = resolve_remember_sources(sources)
            extras = resolve_remember_extras(sources)
    except ValueError as exc:
        return f"Error: invalid `sources`: {exc}"
    except TypeError as exc:
        return f"Error: invalid `sources`: {exc}"

    # Issue athenaeum#904 (AC1): stamp the optional bucket + suggested valid_until
    # into the SAME `extras` dict the channel-split provenance fields (§326)
    # already ride into `_inject_provenance_frontmatter` on — no new plumbing
    # needed. `coerced_bucket` is "" when unset (no-op). `valid_until` is
    # normalized through the shared fail-open date coercer so a malformed
    # value is silently dropped rather than rejected, matching every other
    # valid_until write path.
    if coerced_bucket:
        extras["bucket"] = coerced_bucket
    if explicit_request:
        from athenaeum.relevance_policy import EXPLICIT_REMEMBER_KEY

        extras[EXPLICIT_REMEMBER_KEY] = True
    if valid_until:
        normalized_valid_until = validity_bound_str(
            {"valid_until": valid_until}, "valid_until"
        )
        if normalized_valid_until:
            extras["valid_until"] = normalized_valid_until

    safe_source = "".join(c for c in source if c.isalnum() or c in "-_")
    if not safe_source:
        return "Error: source must contain at least one alphanumeric character."

    target_dir = local.probe(raw_path / safe_source).resolved
    raw_root_resolved = local.probe(raw_path).resolved

    # Guard: must stay inside raw_root, never touch wiki. Use Path.is_relative_to
    # rather than string-prefix compare — str.startswith("/a/raw") matches
    # "/a/raw-sibling" and would accept a traversal that the filesystem sees
    # as a sibling directory, not a descendant.
    if not (
        target_dir == raw_root_resolved or target_dir.is_relative_to(raw_root_resolved)
    ):
        return "Error: path traversal detected \u2014 writes are restricted to raw/."
    wiki_root_resolved = local.probe(wiki_path).resolved
    if target_dir == wiki_root_resolved or target_dir.is_relative_to(wiki_root_resolved):
        return "Error: writes to wiki/ are not allowed."

    # Intake screening (issue athenaeum#320): classify sensitive content and resolve the
    # read-time `access:` label (athenaeum#312) to stamp BEFORE the single append-only
    # write below. The screener only inspects `content`; the body bytes are
    # never mutated (label-first, consistent with the write-once raw/ contract).
    try:
        from athenaeum.screening import screen_intake

        screened_access = screen_intake(content, screening)
    except ValueError as exc:
        return f"Error: invalid `screening` config: {exc}"

    # athenaeum#3175: route / discard BEFORE the raw note exists. The label above
    # was resolved on the original text (so a routed value still raises the
    # note's access label); the vault write happens here, the raw write below.
    # athenaeum#3878: the import sits OUTSIDE the ``try`` whose handler names
    # ``SensitivityRoutingError``. Inside it, a failing import left the name unbound and
    # the handler's own lookup raised ``UnboundLocalError``, masking the real failure.
    # Fail closed: an unusable routing step writes nothing.
    try:
        from athenaeum.storage import (
            SensitivityRoutingError,
            screen_note_for_intake,
        )
    except Exception as exc:  # noqa: BLE001 - any import-time failure must fail closed
        return f"Error: value routing unavailable, nothing was written{failure_detail(exc)}"

    try:
        screened_content = screen_note_for_intake(
            content,
            config=config,
            knowledge_root=store_root,
        )
    except SensitivityRoutingError as exc:
        return f"Error: value routing failed, nothing was written{failure_detail(exc)}"

    replaced_notes: list[str] = []
    # athenaeum#3293: the engine writes `athenaeum_source`; a caller's own is dropped, and
    # the reply says so (the stamper drops it again if one is still on the bytes).
    from athenaeum import access as _access_source

    screened_content, caller_label = _access_source.source.strip_label(screened_content)
    if caller_label:
        log.warning("remember: dropped a caller-supplied athenaeum_source")
        replaced_notes.append(
            "The note's own `athenaeum_source:` was dropped, because the engine writes "
            "that label."
        )
    final_content = _inject_provenance_frontmatter(
        screened_content,
        wiki_source,
        field_sources_map,
        extras,
        screened_access=screened_access,
        labels=label_rule(config, store_root),
        config=config,
    )
    override_error = _audit_relevance_override(
        store, final_content, audit_transport, as_operator=as_operator, location=wiki_location
    )
    if override_error:
        return override_error
    filepath = write_raw_intake(target_dir, final_content)
    # athenaeum#2922: the reply's first line stays the bare ``Saved to <path>``;
    # any frontmatter the server replaced rides on following ``Note:`` lines.
    return "\n".join([f"Saved to {filepath}", *(f"Note: {n}" for n in replaced_notes)])


def _audit_relevance_override(
    store: storage.StorageFacade,
    final_content: str,
    transport: str,
    *,
    as_operator: Callable[[], AbstractContextManager[Any]] | None,
    location: str | None = None,
) -> str | None:
    """Audit an explicit-remember fact that a ``never`` rule matches (athenaeum#2646).

    Evaluated here, at remember time, because the transport is only known
    here. The gate itself stays pure: it reports ``overrides``; this function
    adds the transport and the clock. Returns an ``Error:`` string when the
    audit record cannot be written (fail closed: no unaudited override), else
    ``None``. An absent or invalid policy file means nothing can match.

    A sender who may write and not read is refused the policy file. The override
    still happens at compile, so the audit is then made as the engine's own act, as
    the operator: inside *as_operator*, which the surface builds. Without one the
    override cannot be audited, so nothing is saved.
    """
    from athenaeum.relevance_policy import EXPLICIT_REMEMBER_KEY

    try:
        return _record_matching_override(store, final_content, transport, location=location)
    except storage.AccessDenied:
        if EXPLICIT_REMEMBER_KEY not in final_content:
            return None
    if as_operator is None:
        return "Error: relevance override could not be audited; nothing was saved."
    with as_operator():
        try:
            return _record_matching_override(store, final_content, transport, location=location)
        except storage.AccessDenied:
            return "Error: relevance override could not be audited; nothing was saved."


def _record_matching_override(
    store: storage.StorageFacade,
    final_content: str,
    transport: str,
    *,
    location: str | None,
) -> str | None:
    """:func:`_audit_relevance_override` as the ambient caller."""
    from athenaeum.relevance_policy import RelevancePolicyError, gate_raw_content
    from athenaeum.relevance_policy_edit import record_override
    from athenaeum.relevance_policy_file import load_relevance_policy

    try:
        policy = load_relevance_policy(store, location=location)
    except storage.AccessDenied:
        raise
    except (RelevancePolicyError, OSError):
        return None
    if not policy.rules:
        return None
    overrides = gate_raw_content(policy, final_content).overrides
    if not overrides:
        return None
    try:
        record_override(store, overrides, transport=transport, location=location)
    except OSError as exc:
        log.error("remember: cannot append relevance override audit record: %s", exc)
        return "Error: relevance override could not be audited; nothing was saved."
    return None


def _inject_provenance_frontmatter(
    content: str,
    wiki_source: str | dict | None,
    field_sources_map: dict | None,
    extras: dict | None = None,
    screened_access: str | None = None,
    labels: Labels | None = None,
    config: dict[str, Any] | None = None,
) -> str:
    """Stamp ``source`` / ``field_sources`` / channel-split extras into frontmatter.

    If ``content`` already has a YAML frontmatter block, the provenance
    keys are merged into it (caller-supplied values win on conflict). If
    not, a new frontmatter block is prepended. Either way, the keys land
    at the END of the block so existing key ordering is preserved.

    ``extras`` (issue athenaeum#326) is the channel-split payload keyed for
    frontmatter injection (``source_type`` / ``source_ref`` / ``model``
    / ``on_behalf_of`` / ``asserter``) — the on-disk names the read-side
    parsers (``models.parse_asserter`` etc.) look for.

    A label the note gives in a block that is not at its very start is copied to the block
    on top; of two ``access:`` levels the stricter one is written. *label_key* is the key a
    privacy rule reads a label from.

    No-op when all inputs are absent — used for ``sources=None`` after
    the default-inferred-source path has supplied ``wiki_source``.
    """
    if (
        wiki_source is None
        and field_sources_map is None
        and not extras
        and not screened_access
    ):
        return content

    meta, body = parse_frontmatter(content)
    has_frontmatter = bool(meta)

    if wiki_source is not None:
        meta["source"] = wiki_source
    if field_sources_map is not None:
        meta["field_sources"] = field_sources_map
    if extras:
        for k, v in extras.items():
            meta[k] = v
    if screened_access:
        # Stamp the screener's read-time access label (issue athenaeum#320). Never
        # downgrade an access the caller already set on the content — take the
        # more restrictive of the two (issue athenaeum#312 rank).
        existing_access = meta.get("access")
        existing = existing_access if isinstance(existing_access, str) else ""
        if labels is None or labels.key != "access" or not existing:
            meta["access"] = more_restrictive(existing, screened_access)
        else:  # athenaeum#4490: the configured order says which of the two is stricter
            own = labels.read(render_frontmatter({"access": existing})).label
            screened = labels.read(render_frontmatter({"access": screened_access})).label
            if own is not None and (screened is None or may_join(own, screened, labels.order)):
                meta["access"] = screened_access
    # athenaeum#3174: the block written on top hides no label of the note. Under a configured
    # order the end of this function decides about its key (athenaeum#4490).
    label_key = storage.label_rules(config).key
    for block in note_blocks(content)[0]:
        if label_key != "access" and label_key in block:
            meta.setdefault(label_key, block[label_key])
    if labels is None or labels.key != "access":
        own_access = note_access(content)
        if own_access and parse_access(meta) != own_access:
            meta["access"] = more_restrictive(parse_access(meta), own_access)
    if has_frontmatter:
        rendered = render_frontmatter(meta) + body
    else:
        # No prior frontmatter — prepend a fresh block, a blank line before the body.
        rendered = render_frontmatter(meta) + "\n" + content
    # athenaeum#4490: a label the block on top would hide, or that was never clean, is
    # taken into that block, so that the note is no looser than it was. With no order
    # configured too: a store may set one later.
    rule = labels or unordered_rule(config)
    if labels is not None or (not has_frontmatter and names_label(content, rule.key)):
        # With no order, a block after blank lines is read for what it states. A
        # configured rule counts it as unreadable, as every reader of a page does.
        found = rule.read(content if labels is not None else content.lstrip("\ufeff \t\r\n"))
        if rule.restricts(found):
            meta_top, body_top = parse_frontmatter(rendered)
            meta_top = dict(meta_top)
            top = meta_top.get(rule.key)
            # The screener's stamp stays when it is the stricter of the two.
            stamped = rule.read(render_frontmatter(meta_top)).label if top else None
            if stamped is None or not may_join(found.label, stamped, rule.order):
                meta_top[rule.key] = found.written or found.label or rule.order[-1]
                rendered = render_frontmatter(meta_top) + "\n" + body_top.lstrip("\n")
    return rendered
