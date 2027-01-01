# SPDX-License-Identifier: Apache-2.0
"""Relevance policy — the validated writer, its audit trail and remote proposals.

Issue athenaeum#2649 (slice 7 of the relevance-policy epic athenaeum#2598). The
``set_capture_rule`` MCP tool records "always remember travel preferences" as
**policy**, never as a fact: it appends one rule to
``wiki/_schema/relevance-policy.md`` (:mod:`athenaeum.relevance_policy`) and
nothing enters the corpus.

Two routes, chosen by the transport the server is running under:

* **Local (stdio)** — :func:`apply_rule_edit` edits the file directly and
  appends one record to ``wiki/_relevance_policy_audit.jsonl`` (rules before
  and after, client transport, time). It also holds one ``override`` record
  per explicit-remember fact that a ``never`` rule matched
  (:func:`record_override`, athenaeum#2646).
* **Remote (``--transport http``)** — :func:`file_rule_edit_proposal` only
  appends a proposal to ``wiki/_relevance_policy_edit_proposals.jsonl``
  (modelled on :mod:`athenaeum.policy_pack_edit_proposals`). It surfaces in the
  decision queue as a ``relevance-policy-edit`` item; an operator's
  ``approve`` runs :func:`resolve_rule_edit_proposal`, which applies the edit
  through the same writer (so the audit record is identical, plus the
  proposal id) and a ``reject`` discards it.

**Deterministic.** The caller (a model) supplies a structured rule — a
verdict plus type / tag / subject (and, for a ``route`` rule, a ``store``).
There is no natural-language parsing and no LLM call here.

**Semantics preserved.** The file is read top to bottom and the last matching
rule wins, so a new rule is APPENDED: it overrides any earlier rule it
overlaps and every earlier line (including operator comments) is untouched.
The new text is parsed back through :func:`parse_relevance_policy` with the
loader's own vocabulary before anything is written; an invalid rule, or a
policy file that is already invalid, writes nothing. Forward-only: nothing
here touches existing pages.

Layering: L4 domain/pipeline module. Imports :mod:`athenaeum.relevance_policy`
(L2), :mod:`athenaeum.storage.filestore` (L0) and :mod:`athenaeum.storage.filestore` (L1).
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.clock import now_iso
from athenaeum.ledger_records import resolved_ids as _resolved_ids
from athenaeum.relevance_policy import (
    POLICY_FILENAME,
    RelevancePolicy,
    RelevancePolicyError,
    parse_relevance_policy,
)
from athenaeum.relevance_policy_file import load_relevance_policy, policy_vocabulary
from athenaeum.storage import local

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

#: Schema version stamped on every audit / proposal record.
LEDGER_VERSION = 1

#: Re-plan budget for a policy file that changes between the read and the write.
_EDIT_ATTEMPTS = 5

_REFUSALS = (storage.AccessDenied, local.LocalRefusal, storage.BackendKeyError)

#: Sidecars under ``the wiki``.
AUDIT_FILENAME = "_relevance_policy_audit.jsonl"
PROPOSALS_FILENAME = "_relevance_policy_edit_proposals.jsonl"

OVERRIDE_KIND = "override"
#: A removal command forced past an ``always`` rule's protection (athenaeum#3152).
REMOVAL_OVERRIDE_KIND = "removal-override"
PROPOSAL_KIND = "proposal"
APPROVE_KIND = "approve"
REJECT_KIND = "reject"

#: Decision-queue type string (see ``decision_framing`` / ``decision_answers``).
DECISION_TYPE = "relevance-policy-edit"

_HEADER_ROW = "| Verdict | Type | Tag | Subject |"
_SEPARATOR_ROW = "|---------|------|-----|---------|"
_HEADER_ROW_STORE = "| Verdict | Type | Tag | Subject | Store |"
_SEPARATOR_ROW_STORE = "|---------|------|-----|---------|-------|"


def audit_path(
    knowledge_store: StorageFacade, *, location: str | None = None
) -> Path:
    return knowledge_store.directory("wiki", location=location) / AUDIT_FILENAME


def proposals_path(
    knowledge_store: StorageFacade, *, location: str | None = None
) -> Path:
    return knowledge_store.directory("wiki", location=location) / PROPOSALS_FILENAME


_POLICY_NAME = f"_schema/{POLICY_FILENAME}"


def _append_record(path: Path, record: dict[str, Any]) -> None:
    """Append one JSON line to the ledger at *path* (``O_APPEND`` + ``fsync``)."""
    line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    storage.append_file(path, line, whole_lines=True)


RuleKey = tuple[str, "str | None", "str | None", "str | None", "str | None"]


def normalize_rule(
    verdict: str,
    type_: str | None,
    tag: str | None,
    subject: str | None,
    store: str | None = None,
) -> RuleKey:
    """Canonical ``(verdict, type, tag, subject, store)``: lowercase verdict, blank -> ``None``.

    Raises :class:`RelevancePolicyError` for a value that cannot live in one
    markdown table cell (``|`` or a line break).
    """

    def clean(value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if value in ("", "-"):
            return None
        if any(ch in value for ch in ("|", "\n", "\r", "`")):
            raise RelevancePolicyError(
                f"invalid rule value {value!r}: must not contain '|', a backtick or a line break"
            )
        return value

    return (
        (verdict or "").strip().lower(),
        clean(type_),
        clean(tag),
        clean(subject),
        clean(store),
    )


def _rule_dict(key: RuleKey) -> dict[str, str | None]:
    return {
        "verdict": key[0],
        "type": key[1],
        "tag": key[2],
        "subject": key[3],
        "store": key[4],
    }


def _rule_row(key: RuleKey) -> str:
    cells = key if key[4] is not None else key[:4]
    return "| " + " | ".join(c or "" for c in cells) + " |"


def _keys(policy: RelevancePolicy) -> list[RuleKey]:
    return [(r.verdict, r.type, r.tag, r.subject, r.store) for r in policy.rules]


def _snapshot(policy: RelevancePolicy) -> dict[str, Any]:
    return {
        "hash": policy.canonical_hash()[:8] if policy.present else None,
        "rules": [list(k) for k in _keys(policy)],
    }


def _rule_table_lines(lines: list[str]) -> list[int]:
    """Indices of the ``|`` lines of the RULES table, skipping a class table.

    A ``| Class | Description |`` table (athenaeum#3556) may sit before or after
    the rules table; its rows are never rule rows.
    """
    out: list[int] = []
    in_class = False
    for i, ln in enumerate(lines):
        stripped = ln.strip()
        if not stripped.startswith("|"):
            in_class = False
            continue
        cells = tuple(c.strip().lower() for c in stripped.strip("|").split("|"))
        if cells == ("class", "description"):
            in_class = True
        elif in_class and cells[:4] == ("verdict", "type", "tag", "subject"):
            in_class = False
        if not in_class:
            out.append(i)
    return out


def _widen_header(lines: list[str]) -> None:
    """Widen a four-column header (and its separator row) to five, in place.

    Existing rule rows are left as they are: the loader pads a short row.
    """
    table = _rule_table_lines(lines)
    if not table:
        return
    head = lines[table[0]].strip()
    if len([c for c in head.strip("|").split("|")]) != 4:
        return
    lines[table[0]] = f"{head} Store |"
    if len(table) > 1 and table[1] == table[0] + 1:
        sep = lines[table[1]].strip()
        if all(c.strip() and set(c.strip()) <= set("-: ") for c in sep.strip("|").split("|")):
            lines[table[1]] = f"{sep}-------|"


def _stray_cell_error(existing: str | None) -> str | None:
    """Why a four-column file cannot be widened without changing its meaning.

    A row of a four-column table may carry an extra trailing cell, which the
    four-column parser ignores. Under a five-column header that cell would be a
    ``Store``, so widening would turn ignored text into a validation error (or,
    on a ``route`` row, a destination). Existing rows are never rewritten, so
    the widening is refused instead.
    """
    if not existing:
        return None
    all_lines = existing.splitlines()
    table = [(i + 1, all_lines[i].strip()) for i in _rule_table_lines(all_lines)]
    if not table or len(table[0][1].strip("|").split("|")) != 4:
        return None
    for n, ln in table[1:]:
        cells = [c.strip() for c in ln.strip("|").split("|")]
        if all(c and set(c) <= set("-: ") for c in cells):
            continue
        if len(cells) > 4 and any(c not in ("", "-") for c in cells[4:]):
            return (
                f"line {n}: cannot add a route rule: this row has a fifth cell "
                f"({cells[4]!r}) that the four-column table ignores, and widening the "
                "header to add a Store column would read it as a Store. Edit or remove "
                "the cell in the policy file, then retry"
            )
    return None


def _append_row(existing: str | None, row: str, *, with_store: bool = False) -> str:
    """Insert *row* after the last table row of *existing* (or create the table).

    *with_store* widens a four-column header to five (a ``route`` rule).
    """
    head, sep_row = (
        (_HEADER_ROW_STORE, _SEPARATOR_ROW_STORE) if with_store else (_HEADER_ROW, _SEPARATOR_ROW)
    )
    if not existing:
        return f"{head}\n{sep_row}\n{row}\n"
    lines = existing.splitlines()
    last_table = max(_rule_table_lines(lines), default=None)
    if last_table is None:
        sep = "" if existing.endswith("\n") else "\n"
        return f"{existing}{sep}\n{head}\n{sep_row}\n{row}\n"
    if with_store:
        _widen_header(lines)
    lines.insert(last_table + 1, row)
    return "\n".join(lines) + "\n"


def _plan_edit(
    knowledge_store: StorageFacade,
    key: RuleKey,
    *,
    location: str | None = None,
) -> tuple[RelevancePolicy, RelevancePolicy | None, str, str | None]:
    """``(before, after, new_text, version)``; ``after`` is ``None`` for a no-op.

    *version* is the policy file's version, read BEFORE its text (``None`` when the
    file is absent): storing *new_text* with ``expect=version`` fails when the file
    was replaced after the plan was made.

    Validates the rule by parsing the candidate text with the loader's own
    vocabulary and checking it round-trips (old rules unchanged, new rule
    last). Raises :class:`RelevancePolicyError` on any invalid input,
    including a policy file that is already invalid.
    """
    wiki_path = knowledge_store.directory("wiki", location=location)
    files = storage.dir_view(wiki_path).files
    found = files.meta(_POLICY_NAME)
    version = None if found is None else found.version
    before = load_relevance_policy(knowledge_store, location=location)
    old_keys = _keys(before)
    if old_keys and old_keys[-1] == key:
        return before, None, "", version
    data = files.read(_POLICY_NAME)
    existing = None if data is None else data.decode("utf-8")
    if key[4] is not None:
        problem = _stray_cell_error(existing)
        if problem:
            raise RelevancePolicyError(f"invalid {POLICY_FILENAME}: {problem}")
    new_text = _append_row(existing, _rule_row(key), with_store=key[4] is not None)
    valid_types, valid_tags = policy_vocabulary(knowledge_store, location=location)
    after = parse_relevance_policy(new_text, valid_types, valid_tags)
    if _keys(after) != [*old_keys, key]:  # pragma: no cover - defensive round-trip check
        raise RelevancePolicyError("rule did not round-trip through the policy loader")
    return before, after, new_text, version


def validate_rule(
    knowledge_store: StorageFacade,
    verdict: str,
    type_: str | None,
    tag: str | None,
    subject: str | None,
    store: str | None = None,
    *,
    location: str | None = None,
) -> RuleKey:
    """Normalize and validate a rule against the current policy file and vocabulary."""
    key = normalize_rule(verdict, type_, tag, subject, store)
    _plan_edit(knowledge_store, key, location=location)
    return key


@dataclass(frozen=True)
class EditResult:
    """Outcome of :func:`apply_rule_edit`."""

    changed: bool
    rule: dict[str, str | None]
    before: dict[str, Any]
    after: dict[str, Any]
    policy: RelevancePolicy


def apply_rule_edit(
    knowledge_store: StorageFacade,
    verdict: str,
    type_: str | None = None,
    tag: str | None = None,
    subject: str | None = None,
    store: str | None = None,
    *,
    transport: str,
    proposal_id: str | None = None,
    now: datetime | None = None,
    location: str | None = None,
) -> EditResult:
    """Append one validated rule to the policy file and record the audit entry.

    A rule identical to the file's current last rule is a no-op (nothing
    written, no audit record). Raises :class:`RelevancePolicyError` for an
    invalid rule or an already-invalid policy file; nothing is written then.
    """
    key = normalize_rule(verdict, type_, tag, subject, store)
    wiki_path = knowledge_store.directory("wiki", location=location)
    before, after, new_text, version = _plan_edit(knowledge_store, key, location=location)
    if after is None:
        return EditResult(False, _rule_dict(key), _snapshot(before), _snapshot(before), before)
    files = storage.dir_view(wiki_path).files
    for _attempt in range(_EDIT_ATTEMPTS):
        try:
            files.put(_POLICY_NAME, new_text.encode("utf-8"), expect=version)
        except storage.ConflictError:
            # The policy changed since it was read: plan the rule again from what is there now.
            before, after, new_text, version = _plan_edit(
                knowledge_store, key, location=location
            )
            if after is None:
                return EditResult(
                    False, _rule_dict(key), _snapshot(before), _snapshot(before), before
                )
            continue
        break
    else:
        raise storage.ConflictError(
            f"relevance policy under {wiki_path} kept changing; "
            f"gave up after {_EDIT_ATTEMPTS} attempts"
        )
    record = {
        "v": LEDGER_VERSION,
        "kind": "edit",
        "at": now_iso(now),
        "transport": transport,
        "rule": _rule_dict(key),
        "before": _snapshot(before),
        "after": _snapshot(after),
        "proposal_id": proposal_id,
    }
    _append_record(audit_path(knowledge_store, location=location), record)
    return EditResult(True, _rule_dict(key), _snapshot(before), _snapshot(after), after)


def record_override(
    knowledge_store: StorageFacade,
    overrides: "Sequence[Any]",
    *,
    transport: str,
    now: datetime | None = None,
    location: str | None = None,
) -> int:
    """Append one ``override`` audit record per overridden item (athenaeum#2646).

    *overrides* are :class:`athenaeum.relevance_policy.RelevanceDrop` objects
    from a gate result: a fact flagged ``explicit_remember`` that a ``never``
    rule matched. Each record names the rule, the client *transport* (``stdio``
    or ``http``) and the time, in the same ledger as rule edits. Returns the
    number of records written. Raises ``OSError`` if the ledger is unwritable;
    the caller decides whether that blocks the write.
    """
    if not overrides:
        return 0
    ledger = audit_path(knowledge_store, location=location)
    for drop in overrides:
        record = {
            "v": LEDGER_VERSION,
            "kind": OVERRIDE_KIND,
            "at": now_iso(now),
            "transport": transport,
            "rule": _rule_dict_from(drop.rule),
            "rule_number": drop.rule.number,
            "rule_line": drop.rule.line,
        }
        _append_record(ledger, record)
    return len(overrides)


def record_removal_override(
    knowledge_store: StorageFacade,
    overrides: "Sequence[tuple[str, Any]]",
    *,
    command: str,
    now: datetime | None = None,
    location: str | None = None,
) -> int:
    """Append one ``removal-override`` record per ``(uid, rule)`` forced past protection.

    The audit trail for ``retire-pages --force`` (athenaeum#3152): names the
    page uid, the ``always`` rule that protected it, the command and the time.
    Raises ``OSError`` if the ledger is unwritable.
    """
    if not overrides:
        return 0
    ledger = audit_path(knowledge_store, location=location)
    for uid, rule in overrides:
        record = {
            "v": LEDGER_VERSION,
            "kind": REMOVAL_OVERRIDE_KIND,
            "at": now_iso(now),
            "command": command,
            "uid": uid,
            "rule": _rule_dict_from(rule),
            "rule_number": rule.number,
            "rule_line": rule.line,
        }
        _append_record(ledger, record)
    return len(overrides)


def _rule_dict_from(rule: Any) -> dict[str, str | None]:
    return {
        "verdict": rule.verdict,
        "type": rule.type,
        "tag": rule.tag,
        "subject": rule.subject,
    }


def read_audit(
    knowledge_store: StorageFacade, *, location: str | None = None
) -> list[dict[str, Any]]:
    """Every well-formed audit record, oldest first (torn trailing line tolerated)."""
    return _read_jsonl(audit_path(knowledge_store, location=location))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        data = storage.read_file(path)
    except _REFUSALS:
        raise
    except OSError:
        return []
    if data is None:
        return []
    text = data.decode("utf-8")
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


# ---------------------------------------------------------------------------
# Remote proposals
# ---------------------------------------------------------------------------


def read_proposals_ledger(
    knowledge_store: StorageFacade, *, location: str | None = None
) -> list[dict[str, Any]]:
    return _read_jsonl(proposals_path(knowledge_store, location=location))


def list_pending_proposals(
    knowledge_store: StorageFacade, *, location: str | None = None, each: bool = False
) -> list[dict[str, Any]]:
    """Filed ``relevance-policy-edit`` proposals awaiting approval.

    Of several for one rule only the first, which an answer settles for all of them; with
    *each* every one.
    """
    records = read_proposals_ledger(knowledge_store, location=location)
    resolved = _resolved_ids(records)
    waiting = [
        r for r in records if r.get("kind") == PROPOSAL_KIND and str(r.get("id")) not in resolved
    ]
    if each:
        return waiting
    first: dict[tuple[Any, ...], dict[str, Any]] = {}
    for record in waiting:
        first.setdefault(_rule_of(record), record)
    return list(first.values())


#: So many proposals remote callers may file in one day (UTC), whatever the rules.
MAX_REMOTE_PROPOSALS_A_DAY = 200


class DailyLimitReached(RelevancePolicyError):
    """Remote callers have filed :data:`MAX_REMOTE_PROPOSALS_A_DAY` proposals today."""


def _rule_of(record: dict[str, Any]) -> tuple[Any, ...]:
    """The rule a proposal is for. One filed before the Store column has four elements."""
    return (tuple(record.get("rule_key") or ()) + (None,) * 5)[:5]


def _proposal_id(key: RuleKey, created_at: str, nonce: str = "") -> str:
    at = f"{created_at} {nonce}".strip()
    payload = json.dumps({"rule": list(key), "at": at}, sort_keys=True)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def file_rule_edit_proposal(
    knowledge_store: StorageFacade,
    verdict: str,
    type_: str | None = None,
    tag: str | None = None,
    subject: str | None = None,
    store: str | None = None,
    *,
    rationale: str = "",
    transport: str = "http",
    now: datetime | None = None,
    location: str | None = None,
    remote: bool = False,
) -> tuple[dict[str, Any], bool]:
    """File a proposal; ``(record, created)``.

    The rule is validated up front so an invalid proposal is never queued.
    A second request for a rule that already has a pending proposal returns
    that proposal (``created=False``), unless *remote*: a remote caller gets its own, and
    :func:`list_pending_proposals` puts them together. One of a remote caller for the rule
    the policy already ends with is recorded and settled at once: nobody has to answer it,
    and its caller is told what every other one is. The policy file is NOT touched.

    Raises:
        DailyLimitReached: for a *remote* caller, whatever the rule. Only what such
            callers filed counts.
    """
    key = validate_rule(knowledge_store, verdict, type_, tag, subject, store, location=location)
    created_at = now_iso(now)
    settled = remote and _plan_edit(knowledge_store, key, location=location)[1] is None
    if remote:
        filed = [
            rec
            for rec in read_proposals_ledger(knowledge_store, location=location)
            if rec.get("remote") and str(rec.get("created_at") or "")[:10] == created_at[:10]
        ]
        if len(filed) >= MAX_REMOTE_PROPOSALS_A_DAY:
            raise DailyLimitReached(
                "No more proposals are taken from remote callers today. Try again tomorrow, "
                "or set the rule on the computer that holds the knowledge folder."
            )
    else:
        for rec in list_pending_proposals(knowledge_store, location=location):
            if _rule_of(rec) == key:
                return rec, False
    record = {
        "v": LEDGER_VERSION,
        "kind": PROPOSAL_KIND,
        "id": _proposal_id(key, created_at, secrets.token_hex(8) if remote else ""),
        "created_at": created_at,
        "transport": transport,
        "rule": _rule_dict(key),
        "rule_key": list(key),
        "rationale": rationale,
        **({"remote": True} if remote else {}),
    }
    ledger = proposals_path(knowledge_store, location=location)
    _append_record(ledger, record)
    if settled:
        _append_record(
            ledger,
            {
                "v": LEDGER_VERSION,
                "kind": APPROVE_KIND,
                "id": record["id"],
                "created_at": created_at,
                "answered_at": created_at,
                "note": "the policy already ends with this rule",
            },
        )
    return record, True


@dataclass(frozen=True)
class ResolveResult:
    applied: bool
    error_code: str | None
    message: str


def resolve_rule_edit_proposal(
    knowledge_store: StorageFacade,
    proposal_id: str,
    *,
    approve: bool,
    note: str = "",
    now: datetime | None = None,
    location: str | None = None,
) -> ResolveResult:
    """Approve (apply the edit, audited) or reject a pending proposal, and with it every
    other one that waits for the same rule."""
    records = read_proposals_ledger(knowledge_store, location=location)
    proposal = next(
        (r for r in records if r.get("kind") == PROPOSAL_KIND and str(r.get("id")) == proposal_id),
        None,
    )
    if proposal is None:
        return ResolveResult(
            False, "id_not_found", f"unknown relevance-policy-edit id: {proposal_id}"
        )
    if proposal_id in _resolved_ids(records):
        return ResolveResult(
            False, "already_resolved", f"relevance-policy-edit {proposal_id} already resolved"
        )
    ledger = proposals_path(knowledge_store, location=location)

    def _record(kind: str) -> None:
        same = [
            str(other.get("id"))
            for other in list_pending_proposals(knowledge_store, location=location, each=True)
            if _rule_of(other) == _rule_of(proposal) and str(other.get("id")) != proposal_id
        ]
        for answered in (*same, proposal_id):  # the one that was answered last, as the end mark
            rec = {
                "v": LEDGER_VERSION,
                "kind": kind,
                "id": answered,
                "created_at": now_iso(now),
                "answered_at": now_iso(now),
                "note": note,
            }
            _append_record(ledger, rec)

    if not approve:
        _record(REJECT_KIND)
        return ResolveResult(True, None, "relevance-policy edit rejected; the policy is unchanged")

    rule = proposal.get("rule") or {}
    already_applied = any(
        a.get("proposal_id") == proposal_id
        for a in read_audit(knowledge_store, location=location)
    )
    if not already_applied:  # crash-between-writes guard: edit first, ledger second
        try:
            apply_rule_edit(
                knowledge_store,
                str(rule.get("verdict") or ""),
                rule.get("type"),
                rule.get("tag"),
                rule.get("subject"),
                rule.get("store"),
                transport=str(proposal.get("transport") or "http"),
                proposal_id=proposal_id,
                now=now,
                location=location,
            )
        except RelevancePolicyError as exc:
            return ResolveResult(False, "invalid_rule", str(exc))
    _record(APPROVE_KIND)
    return ResolveResult(True, None, "relevance-policy edit approved and applied")


__all__ = [
    "APPROVE_KIND",
    "AUDIT_FILENAME",
    "DECISION_TYPE",
    "EditResult",
    "PROPOSALS_FILENAME",
    "PROPOSAL_KIND",
    "REJECT_KIND",
    "ResolveResult",
    "apply_rule_edit",
    "audit_path",
    "file_rule_edit_proposal",
    "list_pending_proposals",
    "normalize_rule",
    "proposals_path",
    "read_audit",
    "read_proposals_ledger",
    "resolve_rule_edit_proposal",
    "validate_rule",
]
