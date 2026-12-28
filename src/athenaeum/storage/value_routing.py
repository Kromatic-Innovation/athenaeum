# SPDX-License-Identifier: Apache-2.0
"""Value routing for intake and for the compile run's read (athenaeum#1023, athenaeum#3523).

The storage package's two screens for callers that hold text rather than a store
object: :func:`screen_note_for_intake` screens a raw note before it is written, and
:func:`screen_raw_for_read` screens a raw file in memory before the compile run's
tiers read it. Both use the caller's configuration, so the classes, rules and
locations that apply are the ones the caller was configured with, not whichever
store happens to be open (athenaeum#3523, operator ruling on that issue). They were
the legacy screen in :mod:`athenaeum.sensitivity_routing` (``screen_intake_content``
and ``screen_raw_for_compile``); moving them here leaves that module a classifier.
Every format (pointer, discard marker, vault record, record id) is the one
:mod:`athenaeum.storage.markers` defines.

Design: ``docs/design/sensitivity-value-routing.md``. The points callers rely on:

**Dark by default.** With ``sensitivity.routing.enabled`` unset or false and no
``storage.routes`` rule that applies, the text is returned unchanged.

**Pointer and record id.** A routed value is written to the vault record of its
class and replaced by a pointer keyed by a ``uuid5`` record id derived from
non-secret metadata (the caller's ``raw_ref``, the class and the match's span),
never from the value. Re-screening the same text mints the same id and rewrites
the same record byte for byte. Vault record count is not a distinct-secret count.

**Precedence.** A class whose routing ``action`` is ``"off"`` never routes. Of
overlapping matches the first by ``(span start, class name)`` names the value.

**Fail closed.** :class:`SensitivityRoutingError` is raised, never a partly redacted
text, for: an invalid ``sensitivity.*`` configuration, a match with no text span, a
class no rule places (athenaeum#3168), a vault location that participates in the
corpus, or any failure writing a record. Its message carries non-secret metadata
only (ref, class, span, exception type). A discarded class (``to: []``) writes no
record; its value is replaced by the fixed discard marker.

Layering: the storage seam. It resolves :mod:`athenaeum.sensitivity` by name at call
time (that module imports the storage package), and it must not import
:mod:`athenaeum.sensitivity_routing`.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

from athenaeum import sensitivity
from athenaeum.config import StorageConfigError, resolve_sensitivity_routing
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage.markers import (
    POINTER_RE,
    SensitivityRoutingError,
    class_routing_action,
    discard_marker,
    field_class_name,
    field_record_id_for,
    field_text,
    missing_rule_message,
    pointer_text,
    record_id_for,
    render_vault_record,
)
from athenaeum.storage.routing import (
    RemovedRoutingKeysError,
    RouteDecision,
    available_adapters,
    note_discard,
    route_for,
    route_for_sensitivity_class,
    write_raw_intake,
)
from athenaeum.storage.vault_records import MAX_ID_PROBES, free_or_matching_record_id
from athenaeum.storage.wiki_dir import dir_view

__all__ = [
    "SensitivityRoutingError",
    "class_routing_action",
    "refuse_unrouted_value_classes",
    "screen_note_for_intake",
    "screen_raw_for_read",
    "vault_root_for_class",
    "write_raw_intake_screened",
]


def _class_decision(sensitivity_class: str, config: dict[str, Any] | None) -> RouteDecision:
    """The ``storage.routes`` / ``storage.mapping`` decision for a class, or a refusal.

    A class with no rule is refused, naming the rule to write (athenaeum#3168).
    """
    try:
        decision = route_for_sensitivity_class(sensitivity_class, config) or route_for(
            sensitivity_class, config=config
        )
    except StorageConfigError as exc:
        raise SensitivityRoutingError(
            f"sensitivity class {sensitivity_class!r} storage.mapping is invalid: {exc}"
        ) from exc
    if decision.rule is None:
        raise SensitivityRoutingError(missing_rule_message(sensitivity_class))
    return decision


def refuse_unrouted_value_classes(config: dict[str, Any] | None) -> None:
    """Refuse a class that value routing would route but no rule places (athenaeum#3168).

    With ``sensitivity.routing.enabled`` on, every defined class that has a
    recogniser and is not switched ``off`` needs a ``storage.routes`` rule (or a
    ``storage.mapping`` entry). Raises :class:`SensitivityRoutingError` naming the
    rule to write. A class with no recogniser can match nothing and is not checked.
    """
    try:
        routing_cfg = resolve_sensitivity_routing(config)
        if not routing_cfg.get("enabled", False):
            return
        classes = sensitivity.available_classes(config)
    except (ValueError, sensitivity.SensitivityConfigError) as exc:
        raise SensitivityRoutingError(f"sensitivity configuration is invalid: {exc}") from exc
    for name in sorted(classes):
        if not classes[name].recognizers:
            continue
        if class_routing_action(name, routing_cfg) != "route":
            continue
        _class_decision(name, config)


def vault_root_for_class(
    sensitivity_class: str,
    config: dict[str, Any] | None,
    knowledge_root: Path,
) -> Path:
    """The vault root of *sensitivity_class*'s one destination.

    Fails closed on a location that participates in the corpus, and on a class
    whose rule discards (it has no vault).
    """
    decision = _class_decision(sensitivity_class, config)
    if not decision.targets:
        raise SensitivityRoutingError(
            f"sensitivity class {sensitivity_class!r} is discarded ({decision.rule}); "
            "there is no vault root"
        )
    name = decision.targets[0]
    try:
        adapter = available_adapters(config)[name]
    except (StorageConfigError, KeyError) as exc:
        raise SensitivityRoutingError(
            f"sensitivity class {sensitivity_class!r} storage.mapping is invalid: {exc}"
        ) from exc
    # Outside the corpus, NOT ``decision.sensitive`` (athenaeum#3161).
    if adapter.corpus_policy.in_corpus:
        raise SensitivityRoutingError(
            f"storage.mapping routes sensitivity class {sensitivity_class!r} "
            f"to adapter {adapter.name!r}, which participates in the "
            "corpus — refusing to write a routed sensitive value there "
            "(fail closed)"
        )
    return adapter.resolve_root(knowledge_root) / "sensitivity" / sensitivity_class


def atomic_write_text(path: str | os.PathLike[str], text: str) -> None:
    """Write one vault record atomically through the storage seam (parents are created).

    The name and the ``(path, text)`` call shape are a test seam (tests replace this
    function on this module to inject a failing write); change them with this function.
    """
    target = Path(path)
    dir_view(target.parent).pages.put(target.name, text.encode("utf-8"))


def _collision_free_record_id(record_id: str, *, value: str, vault: Path) -> str:
    """The first deterministic id from *record_id* whose record is absent or holds *value*."""
    candidate = free_or_matching_record_id(vault, record_id, value)
    if candidate is None:
        raise SensitivityRoutingError(
            f"{vault.name}: no free vault record id after {MAX_ID_PROBES} probes — failing closed"
        )
    return candidate


def _route_one_field(
    *,
    raw_ref: str,
    page_type: str,
    key: str,
    value: Any,
    target: str,
    config: dict[str, Any] | None,
    knowledge_root: Path,
) -> str:
    """Write one routed frontmatter field's value to its vault; return the pointer."""
    sensitivity_class = field_class_name(page_type)
    text = field_text(value)
    record_id = field_record_id_for(raw_ref, sensitivity_class, key)
    try:
        adapter = available_adapters(config)[target]
        if adapter.corpus_policy.in_corpus:
            raise SensitivityRoutingError(
                f"storage rule routes field {key!r} of page type {page_type!r} to "
                f"adapter {adapter.name!r}, which participates in the "
                "corpus — refusing to write a routed value there (fail closed)"
            )
        vault = adapter.resolve_root(knowledge_root) / "sensitivity" / sensitivity_class
    except (StorageConfigError, KeyError) as exc:
        raise SensitivityRoutingError(
            f"field {key!r} of page type {page_type!r}: storage configuration is invalid"
        ) from exc
    record_id = _collision_free_record_id(record_id, value=text, vault=vault)
    rendered = render_vault_record(
        record_id=record_id,
        sensitivity_class=sensitivity_class,
        source_ref=raw_ref,
        value=text,
    )
    _write_vault_record(raw_ref, vault / f"{record_id}.md", rendered, target)
    return pointer_text(sensitivity_class, record_id)


def _write_vault_record(raw_ref: str, path: Path, rendered: str, target: str) -> None:
    """Write one vault record; a failure raises, naming the destination (never a value)."""
    try:
        atomic_write_text(path, rendered)
    except Exception as exc:
        raise SensitivityRoutingError(
            f"{raw_ref}: write on storage target {target!r} failed ({type(exc).__name__})"
        ) from exc


def _route_one(
    *,
    raw_ref: str,
    sensitivity_class: str,
    start: int,
    end: int,
    value: str,
    config: dict[str, Any] | None,
    knowledge_root: Path,
    probe_collisions: bool = False,
) -> str:
    decision = _class_decision(sensitivity_class, config)
    if decision.discarded:
        # A discarded class writes no record. Only the rule's counter moves.
        note_discard(decision.rule)
        return discard_marker(sensitivity_class)
    record_id = record_id_for(raw_ref, sensitivity_class, start, end)
    vault = vault_root_for_class(sensitivity_class, config, knowledge_root)
    if probe_collisions:
        record_id = _collision_free_record_id(record_id, value=value, vault=vault)
    rendered = render_vault_record(
        record_id=record_id,
        sensitivity_class=sensitivity_class,
        source_ref=raw_ref,
        value=value,
    )
    _write_vault_record(raw_ref, vault / f"{record_id}.md", rendered, decision.targets[0])
    return pointer_text(sensitivity_class, record_id)


def _route_values(
    *,
    raw_ref: str,
    text: str,
    frontmatter: dict[str, Any] | None,
    config: dict[str, Any] | None,
    knowledge_root: Path,
    probe_collisions: bool = False,
) -> str:
    """Scan *text*, route every matching, routable value, return the redacted text.

    *raw_ref* is a stable, non-secret reference to the text being screened, used to
    derive each match's record id and to name it in an error. *probe_collisions*
    moves an id whose record holds a different value to the next free one,
    deterministically (the intake call site, athenaeum#3175). Returns *text*
    unchanged with routing off or nothing routable matched.
    """
    try:
        routing_cfg = resolve_sensitivity_routing(config)
    except ValueError as exc:
        raise SensitivityRoutingError(
            f"{raw_ref}: sensitivity.routing config is invalid: {exc}"
        ) from exc

    if not routing_cfg.get("enabled", False):
        return text

    refuse_unrouted_value_classes(config)

    try:
        matches = sensitivity.classify(text=text, frontmatter=frontmatter, config=config)
    except sensitivity.SensitivityConfigError as exc:
        raise SensitivityRoutingError(
            f"{raw_ref}: sensitivity classification config is invalid: {exc}"
        ) from exc

    routable = [
        m for m in matches if class_routing_action(m.sensitivity_class, routing_cfg) == "route"
    ]
    if not routable:
        return text

    unresolvable = [m for m in routable if m.match.span is None]
    if unresolvable:
        classes = sorted({m.sensitivity_class for m in unresolvable})
        raise SensitivityRoutingError(
            f"{raw_ref}: {len(unresolvable)} sensitivity match(es) in class(es) "
            f"{classes} have no text span (frontmatter-field match) — "
            "field-based routing is not implemented in this slice; failing "
            "closed rather than leaving the value unredacted"
        )

    resolved: list[tuple[int, int, Any]] = []
    for m in routable:
        span = m.match.span
        assert span is not None, "unresolvable (None-span) matches were raised above"
        resolved.append((span[0], span[1], m))

    ordered = sorted(resolved, key=lambda t: (t[0], t[2].sensitivity_class))
    kept: list[tuple[int, int, Any]] = []
    last_end = -1
    for start, end, m in ordered:
        if start < last_end:
            continue
        kept.append((start, end, m))
        last_end = end

    # Every vault record is written BEFORE any text is changed, so a failure part way
    # never leaves a half-redacted string.
    pointers: dict[tuple[int, int], str] = {}
    for start, end, m in kept:
        value = text[start:end]
        try:
            pointer = _route_one(
                raw_ref=raw_ref,
                sensitivity_class=m.sensitivity_class,
                start=start,
                end=end,
                value=value,
                config=config,
                knowledge_root=knowledge_root,
                probe_collisions=probe_collisions,
            )
        except SensitivityRoutingError:
            raise
        except Exception as exc:
            # Any vault-write failure becomes a SensitivityRoutingError, so the
            # fail-closed contract holds whatever the cause.
            raise SensitivityRoutingError(
                f"{raw_ref}: failed to write sensitivity class "
                f"{m.sensitivity_class!r} value to the secret vault "
                f"({type(exc).__name__}) — failing closed"
            ) from exc
        pointers[(start, end)] = pointer

    redacted = text
    for start, end, _m in sorted(kept, key=lambda t: t[0], reverse=True):
        redacted = redacted[:start] + pointers[(start, end)] + redacted[end:]
    return redacted


def screen_raw_for_read(
    raw: Any,
    *,
    config: dict[str, Any] | None,
    knowledge_root: Path,
) -> tuple[dict[str, Any], str]:
    """The compile run's first read of a raw: route free-text values, drop discarded fields.

    The one call both transports (``librarian.process_one`` and the batch transport)
    make before any tier reads ``raw.content`` (athenaeum#3168). It changes only the
    in-memory ``raw``, never the file, so a raw an outside program dropped and nobody
    adopted reaches the model with its values pointered (athenaeum#3523):

    1. Free-text values in the body are routed (frontmatter untouched).
    2. A frontmatter field a ``storage.routes`` rule with ``to: []`` discards is
       removed. A page type discarded whole is left for the capture gate; a bad
       storage table surfaces where the page destination is resolved.

    Returns the re-parsed ``(frontmatter, body)``. Raises
    :class:`SensitivityRoutingError` on a routing failure (fail closed).
    """
    knowledge_root = Path(os.path.abspath(os.path.expanduser(os.fspath(knowledge_root))))
    raw_meta, raw_body = parse_frontmatter(raw.content)
    preamble = raw.content[: len(raw.content) - len(raw_body)]
    redacted_body = _route_values(
        raw_ref=raw.ref,
        text=raw_body,
        frontmatter=raw_meta,
        config=config,
        knowledge_root=knowledge_root,
    )
    if redacted_body != raw_body:
        raw._content = preamble + redacted_body
    raw_type = str(raw_meta.get("type") or "").strip()
    discarded_keys: dict[str, str] = {}
    if raw_type:
        try:
            if not route_for(raw_type, config=config).discarded:
                for key in raw_meta:
                    decision = route_for(raw_type, str(key), config=config)
                    if decision.discarded and decision.rule is not None:
                        discarded_keys[str(key)] = decision.rule
        except StorageConfigError as exc:
            # A rule that cannot be read must not read as "no rule": the file would
            # go on unscreened. Fail closed.
            raise SensitivityRoutingError(f"storage.routes is invalid: {exc}") from exc
    if discarded_keys:
        for rule in discarded_keys.values():
            note_discard(rule)
        _, body_now = parse_frontmatter(raw.content)
        raw._content = (
            render_frontmatter({k: v for k, v in raw_meta.items() if str(k) not in discarded_keys})
            + "\n"
            + body_now
        )
    return parse_frontmatter(raw.content)


def _derived_intake_ref(
    meta: dict[str, object],
    body: str,
    screened_keys: set[str],
    config: dict[str, Any] | None,
) -> str:
    """A stable ref for a note with none supplied: the text, screened values blanked.

    Blanking each value first keeps the ref a function of the surrounding text only,
    so it cannot be a guessable digest of a low-entropy value. Two notes that differ
    only in the value share a ref, which ``probe_collisions`` handles.
    """
    try:
        spans = sorted(
            m.match.span
            for m in sensitivity.classify(text=body, frontmatter=meta, config=config)
            if m.match.span is not None
        )
    except sensitivity.SensitivityConfigError:
        spans = []
    blanked, pos = [], 0
    for start, end in spans:
        if start < pos:
            continue
        blanked.append(body[pos:start])
        pos = end
    blanked.append(body[pos:])
    kept = {str(k): v for k, v in meta.items() if str(k) not in screened_keys}
    digest = hashlib.sha256(
        ("\x00".join(blanked) + "\x01" + repr(sorted(kept.items()))).encode("utf-8")
    ).hexdigest()
    return f"intake:{digest}"


def screen_note_for_intake(
    content: str,
    *,
    raw_ref: str | None = None,
    config: dict[str, Any] | None,
    knowledge_root: Path,
) -> str:
    """Screen one raw note's text at write time: route or discard, return what to write.

    Run before the raw note exists (athenaeum#3175):

    1. Free-text values in the body are routed to their vault or replaced by the
       fixed discard marker.
    2. A frontmatter field a rule routes for the note's declared ``type`` has its
       value written to the vault and replaced by a pointer; a field a rule
       discards is removed.

    Every vault write happens here, before the caller writes the note: a failure
    raises :class:`SensitivityRoutingError` and nothing has been written for it.
    *raw_ref* must be stable for the same note (the record ids derive from it);
    left out, it is derived from the text with every screened value blanked, so a
    retry converges on the same records. With no rule that applies, *content* is
    returned unchanged, byte for byte.
    """
    knowledge_root = Path(os.path.abspath(os.path.expanduser(os.fspath(knowledge_root))))
    meta, body = parse_frontmatter(content)
    preamble = content[: len(content) - len(body)]
    raw_type = str(meta.get("type") or "").strip()
    discarded: dict[str, str] = {}
    routed: dict[str, tuple[str, ...]] = {}
    if raw_type:
        try:
            if not route_for(raw_type, config=config).discarded:
                for key in meta:
                    decision = route_for(raw_type, str(key), config=config)
                    if decision.discarded and decision.rule is not None:
                        discarded[str(key)] = decision.rule
                    elif decision.targets:
                        routed[str(key)] = decision.targets
        except RemovedRoutingKeysError:
            # Writing the note unscreened would put values on disk the previous
            # release kept off it. Refuse instead (athenaeum#3173).
            raise
        except StorageConfigError as exc:
            # Not "no rule": the note would be written with its routed values on it.
            raise SensitivityRoutingError(f"storage.routes is invalid: {exc}") from exc

    if not discarded and not routed:
        try:
            routing_on = bool(resolve_sensitivity_routing(config).get("enabled", False))
        except ValueError:
            routing_on = True  # _route_values below raises the named error
        if not routing_on:
            return content

    if raw_ref is None:
        try:
            raw_ref = _derived_intake_ref(meta, body, set(discarded) | set(routed), config)
        except Exception:  # noqa: BLE001 - the screen below fails closed on a bad config
            raw_ref = "intake:unkeyed"
    redacted_body = _route_values(
        raw_ref=raw_ref,
        text=body,
        frontmatter=meta,
        config=config,
        knowledge_root=knowledge_root,
        probe_collisions=True,
    )

    if not discarded and not routed:
        return content if redacted_body == body else preamble + redacted_body

    new_meta: dict[str, object] = {}
    for key, value in meta.items():
        k = str(key)
        if k in discarded:
            note_discard(discarded[k])
            continue
        if k in routed:
            if isinstance(value, str) and POINTER_RE.fullmatch(value.strip()):
                # Already a pointer: screened before. Screening is idempotent.
                new_meta[key] = value
                continue
            new_meta[key] = _route_one_field(
                raw_ref=raw_ref,
                page_type=raw_type,
                key=k,
                value=value,
                target=routed[k][0],
                config=config,
                knowledge_root=knowledge_root,
            )
            continue
        new_meta[key] = value
    return render_frontmatter(new_meta) + "\n" + redacted_body


def write_raw_intake_screened(
    target_dir: Path,
    content: str,
    *,
    config: dict[str, Any] | None,
    knowledge_root: Path,
    raw_ref: str | None = None,
) -> Path:
    """Screen *content*, then persist it as one raw-intake file (athenaeum#3175).

    The entry point intake code uses for content that is not yet screened: any
    value a ``storage.routes`` / ``sensitivity`` rule routes goes to its vault
    first and the note carries a pointer; a discarded value is replaced by the
    fixed marker (or the field is dropped). Only then is the raw note written
    through :func:`write_raw_intake`. A failed vault write raises
    :class:`SensitivityRoutingError` and writes
    nothing. *raw_ref* is a stable reference to the note (the same value on a
    retry), used to derive the deterministic vault record ids.

    With no rule that applies the bytes written are exactly those
    :func:`write_raw_intake` would write. :func:`write_raw_intake` stays for
    content that was already screened.
    """
    screened = screen_note_for_intake(
        content, raw_ref=raw_ref, config=config, knowledge_root=knowledge_root
    )
    return write_raw_intake(target_dir, screened)
