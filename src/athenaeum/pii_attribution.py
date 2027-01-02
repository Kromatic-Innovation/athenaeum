# SPDX-License-Identifier: Apache-2.0
"""Contact-value attribution seam — checks D1-D4 (issue athenaeum#2210).

Child B of epic athenaeum#2192, designed in
``docs/design/attribution-verification.md`` §4 ("The seam") and §5
("Deterministic check catalogue"). Implements north-star §2.12 ("filing is
verification") for exactly one value class: contact values (email addresses
and phone numbers) on person records.

**What this module owns.** :func:`check_contact_attribution`, the ONE seam
every contact-value writer calls before it would put a value on a record. It
runs four deterministic checks, cheapest first:

- **D1, non-personal identifier** — two tiers. *D1-narrow* (relay/notification
  local-part prefixes, the operator's own addresses and mailer domains on a
  non-owner page, and :func:`athenaeum.pii.is_service_address` hits) is
  enforced in every mode from this issue onward. *D1-domain* (whole-domain
  relay entries) is observe-only until a narrowed list exists — a whole-domain
  entry over-denies that domain's real employees. A role local part
  (``info``/``hello``/``hi``/``team``/``contact``) passes on a non-person
  target, or when its domain matches an address already on the target's own
  record; otherwise it is ``suspect``.
- **D2, held elsewhere** — another uid's contact record already lists the
  value. A record whose uid has no live wiki page does not count.
- **D3, target is not a person** — the target's declared type is not
  ``person``, or its name matches a ``company`` page's name/alias.
- **D4, fan-out** — the value already sits on two or more uids.

A ``non-personal`` verdict stops the run (no further check is consulted). A
``suspect`` verdict does not — every remaining check still runs so later
escalation sees all the evidence.

**Child C (athenaeum#2215) adds three more checks, run after D1-D4 on every
value that reaches them:**

- **C1, inline elsewhere** — the value appears as a raw token in another
  uid's wiki page BODY. An inverted index (``value_key`` to uids) is built
  once per :class:`AttributionContext`, from the same token detectors the
  PII lint uses (:func:`athenaeum.contact_patterns.find_inline_emails` /
  :func:`athenaeum.pii.find_inline_phones`), never a per-value search.
- **C2, local part names someone else** — the local part of an email value
  matches another known person's full name, or their ``flast``/
  ``first.last``/``firstlast`` form, and does not ALSO match the target's
  own name or aliases. A bare first name never fires. Built once per
  context from :class:`athenaeum.models.EntityIndex` names and aliases.
- **C3, source context** — when ``source_ref`` resolves to a still-existing
  raw file or page, fires when the value is absent from it, or sits within
  a short configurable window of an attribution label or another known
  person's name. Absence of a source is not evidence (design §17 risk 3):
  this check simply does not fire.

Only D1-narrow is enforced; C1-C3 are observe-only evidence exactly like
D1-role/D2-D4 — no writer in this issue's scope changes what it writes
because of a C-check (design's "Observe mode is preserved").

**What this module does NOT own.** It never writes a contact record — see
:func:`athenaeum.pii.record_observed_contact_value` and friends for that. It
DOES write two things, because this is also where suspects and verdicts live
(design §4.3): the attribution log (:func:`log_attribution_verdict`, one JSONL
row per verdict, never carrying the value) and the suspect park file
(:func:`park_suspect`, one markdown record per parked (value, target) pair,
idempotent — re-parking merges into the same file). Only D1-narrow is
enforced in this issue (athenaeum#2220 owns enforcement beyond that); every
writer calls this seam in **observe mode**: it logs the verdict and parks a
**shadow** suspect entry, then behaves exactly as it does today. A D1-narrow
verdict parks a **non-shadow** suspect entry (:func:`is_d1_narrow`) and the
writer must not file the value — see each call site's docstring for how it
does that.

Layering: L3. Imports :mod:`athenaeum.pii` (L3 sibling — no cycle: ``pii``
only reaches this module through a function-local import at its own writer
call site), :mod:`athenaeum.calibration` (L3 sibling, issue athenaeum#2219 —
the audit sampler + the threshold ledger-override reader's action-id
helper; no cycle either, ``calibration.py`` never imports this module),
the settings modules (L2), :mod:`athenaeum.models` (L1), and
:mod:`athenaeum.storage.filestore` / :mod:`athenaeum.storage.filestore` (L0) at module scope.
Never imported by :mod:`athenaeum.pii` at module scope, which is the whole
reason this is a separate module rather than growing inside ``pii.py``: the
design (§5.2) lifts the owner-address helper out of the L4 ``dedupe`` module
specifically so this L3 seam never needs an L4 import, and a module-scope
``pii -> pii_attribution`` edge would still be a same-layer sibling edge but
is avoided anyway to keep ``pii.py``'s own import set unchanged for its
existing consumers (see ``tests/test_import_budget.py``'s pinned set for
:mod:`athenaeum.search`, which imports ``pii`` transitively).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import uuid
import weakref
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import yaml

from athenaeum import (
    attribution_settings,
    contact_patterns,
    owner_settings,
    pii,
    spend_settings,
    storage,
    suspect_records,
)
from athenaeum.calibration import (
    ATTRIBUTION_TIER_NAME,
    attribution_threshold_action_id,
    auto_apply_threshold_ledger_override_for,
    read_calibration_ledger,
    record_audit_recommendation,
    record_audit_review,
    sample_tier_decision,
)
from athenaeum.calibration import AUDIT_KIND as _CALIBRATION_AUDIT_KIND
from athenaeum.calibration import REVIEW_KIND as _CALIBRATION_REVIEW_KIND
from athenaeum.clock import now_iso
from athenaeum.json_utils import extract_json_object
from athenaeum.models import (
    EntityIndex,
    EscalationItem,
    TokenUsage,
    cache_usage_counts,
    parse_frontmatter,
    render_frontmatter,
    resolve_page_type,
)
from athenaeum.note_rights import ALL_RIGHTS, NoteRights
from athenaeum.privacy_rules import (
    default_rule,
)
from athenaeum.prompt_safety import fence_untrusted
from athenaeum.provider import (
    LLMBackend,
    resolve_max_tokens,
    resolve_thinking,
    response_text,
    with_retry,
)
from athenaeum.storage import (
    BackendKeyError,
    ConflictError,
    StorageConfigError,
    append_file,
    dir_view,
    load_entity_index,
    local,
    note_discard,
    read_file,
)
from athenaeum.stuck_ledger import is_machine_failure
from athenaeum.vault_declaration import require_declared_vault_data

if TYPE_CHECKING:
    from athenaeum.provider import MessageParam, ThinkingConfigParam

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Writer ids (design §4.2) — the membership list the writer-inventory guard
# (issue athenaeum#2210 AC "Writer inventory guard") checks against. athenaeum#2216
# (prose-compile scrub) and athenaeum#2212 (model escalation / re-attribution)
# extend this tuple; this issue wires exactly these four.
# ---------------------------------------------------------------------------

WRITER_OBSERVED_CONTACT = "observed-contact"
WRITER_CORRECTION_ADD = "correction-add"
WRITER_PII_MIGRATION = "pii-migration"
WRITER_CONTACT_FOLD = "contact-fold"
#: issue athenaeum#2216 (prose-compile scrub): the tier-3 create/merge
#: convergence helpers' writer id — see "Prose-compile scrub" below.
WRITER_PROSE_COMPILE = "prose-compile"

#: issue athenaeum#2212 (model escalation / re-attribution): the placement
#: executor's own writer id. Design §7.2 — "every filing goes back through
#: :func:`check_contact_attribution` with ``writer="re-attribution"`` before
#: it writes" — so the re-check a placement performs is attributable to the
#: placement itself rather than to whichever writer originally proposed the
#: value.
WRITER_RE_ATTRIBUTION = "re-attribution"

#: issue athenaeum#2218 (``athenaeum contact-surface-lint --attribution``): the
#: read-only backfill report's own writer id. Design §10.4 — the lint runs
#: :func:`check_contact_attribution` in REPORT mode over every (value, uid)
#: pair on the surface, and "writes nothing except attribution-log rows
#: marked ``writer="lint"``" (the issue's AC2). It never parks a suspect
#: (only a real writer decides how to act on a verdict for its own mode —
#: design §4.1), so it never needs the enforce-vs-shadow distinction the
#: other writers' ``park_suspect`` calls encode.
WRITER_LINT = "lint"

#: The four writers issue athenaeum#2210 wires, plus athenaeum#2216's
#: prose-compile scrub, athenaeum#2212's re-attribution placement, and
#: athenaeum#2218's read-only lint report.
#: Membership, not count, is what the writer-inventory guard test asserts
#: (future children extend this set further).
WRITER_IDS: tuple[str, ...] = (
    WRITER_OBSERVED_CONTACT,
    WRITER_CORRECTION_ADD,
    WRITER_PII_MIGRATION,
    WRITER_CONTACT_FOLD,
    WRITER_PROSE_COMPILE,
    WRITER_RE_ATTRIBUTION,
    WRITER_LINT,
)

# ---------------------------------------------------------------------------
# Dispositions and check ids
# ---------------------------------------------------------------------------

DISPOSITION_PASS = "pass"
DISPOSITION_NON_PERSONAL = "non-personal"
DISPOSITION_SUSPECT = "suspect"

#: D1 fires one of three check ids depending on which D1 branch matched.
#: Only ``D1-narrow`` is enforced (see :func:`is_d1_narrow`) — ``D1-domain``
#: and ``D1-role`` share D1's *disposition* column in the design table but
#: are observe-only, so the check id (not the disposition alone) is what a
#: writer must inspect to decide enforcement.
CHECK_D1_NARROW = "D1-narrow"
CHECK_D1_DOMAIN = "D1-domain"
CHECK_D1_ROLE = "D1-role"
CHECK_D2_HELD_ELSEWHERE = "D2"
CHECK_D3_NOT_A_PERSON = "D3"
CHECK_D4_FAN_OUT = "D4"

#: Child C (athenaeum#2215) check ids. Unlike D1, none of these has a
#: sub-tier -- the design table (§5.1) lists each as a single row.
CHECK_C1_INLINE_ELSEWHERE = "C1"
CHECK_C2_LOCAL_PART_NAMES_OTHER = "C2"
CHECK_C3_SOURCE_CONTEXT = "C3"

#: Built-in relay/notification local-part prefixes (the "noreply family"),
#: extendable through ``librarian.attribution.relay_local_prefixes``
#: (:func:`athenaeum.attribution_settings.resolve_relay_local_prefixes`). Matched as a
#: local-part PREFIX, case-insensitively, against the normalized local part
#: (design §5.1, D1-narrow).
BUILTIN_RELAY_LOCAL_PREFIXES: frozenset[str] = frozenset(
    {
        "noreply",
        "no-reply",
        "donotreply",
        "do-not-reply",
        "mailer-daemon",
        "postmaster",
        "notifications",
        "notification",
        "automated",
        "auto-confirm",
        "bounce",
        "bounces",
    }
)

#: Role local parts (design §5.1, D1-narrow's third bullet) — never
#: operator-extendable in this design; the issue names exactly these five.
ROLE_LOCAL_PARTS: frozenset[str] = frozenset({"info", "hello", "hi", "team", "contact"})

#: Built-in C3 attribution-label phrases (design §5.1's C3 row), extendable
#: through ``librarian.attribution.context_labels``
#: (:func:`athenaeum.attribution_settings.resolve_attribution_context_labels`). Matched as
#: a case-insensitive substring of the window of source text around a value
#: occurrence. ``"from:"`` is deliberately NOT here — see
#: :data:`QUOTED_BLOCK_LABEL`.
BUILTIN_CONTEXT_LABELS: frozenset[str] = frozenset(
    {
        "referred by",
        "introduced by",
        "cc",
        "via",
        "on behalf of",
        "forwarded",
    }
)

#: The one C3 label the design singles out as needing EXTRA context (§5.1:
#: ``"from:"`` in a quoted block): on its own, "from:" is far too common a
#: prose token to be evidence, so unlike :data:`BUILTIN_CONTEXT_LABELS` it
#: only counts when the specific occurrence sits on a line that is itself a
#: quoted-block line (starts with ``>``, the plain-text email quote marker,
#: after stripping leading whitespace) -- the shape a forwarded/replied
#: message's quoted headers take. Never operator-extendable, same reasoning
#: as :data:`ROLE_LOCAL_PARTS`: this is a single named shape, not a list.
QUOTED_BLOCK_LABEL: str = "from:"

#: Schema version stamped on every attribution-log row, mirroring
#: :data:`athenaeum.pii.OBSERVATION_LOG_VERSION`'s convention.
ATTRIBUTION_LOG_VERSION = 1

#: Ledger filename, written under the contacts (excluded) surface root
#: (design §4.3).
ATTRIBUTION_LOG_FILENAME = "_attribution_log.jsonl"

#: Per-deployment HMAC key file, minted on first use (design §4.3's
#: ``value_key``) and stored on the excluded surface alongside the log and
#: suspect files — never in the wiki, never derivable from the log alone.
ATTRIBUTION_KEY_FILENAME = "_attribution/_key"

#: Suspect park directory, relative to the contacts root (design §4.3).
ATTRIBUTION_SUSPECTS_DIRNAME = "_attribution/suspects"


def _local_and_domain(value: str) -> tuple[str, str]:
    """Split a normalized email-shaped *value* into ``(local, domain)``.

    Both lowercased. A *value* with no ``@`` (e.g. a phone number) yields
    ``(value, "")`` — every email-shaped check below is then simply inert for
    it, which is the correct behavior: none of D1's email-specific branches
    apply to a phone number.
    """
    normalized = contact_patterns.normalize_identifier(value)
    if "@" not in normalized:
        return normalized, ""
    local, _, domain = normalized.rpartition("@")
    return local, domain


@dataclass(frozen=True)
class CheckEvidence:
    """One fired check and its evidence — uids and labels, never the value.

    ``label`` names WHAT matched (a relay prefix, a role local part, a
    domain) — never the contact value itself, so a log or memo built from
    this can never leak the value it is evidence about.
    """

    check_id: str
    uids: tuple[str, ...] = ()
    label: str | None = None


@dataclass(frozen=True)
class AttributionVerdict:
    """The seam's answer for one (value, target) pair (design §4.1).

    ``disposition`` is one of :data:`DISPOSITION_PASS`,
    :data:`DISPOSITION_NON_PERSONAL`, :data:`DISPOSITION_SUSPECT`.
    ``checks`` is the ordered list of fired checks (empty for ``pass``).
    ``candidates`` are uids the evidence points at as possible owners
    (deduped, first-seen order). ``value_key`` is the keyed hash from
    :func:`value_key_for`, provided here so a caller never has to recompute
    it to log or park this verdict.
    """

    disposition: str
    checks: tuple[CheckEvidence, ...] = ()
    candidates: tuple[str, ...] = ()
    value_key: str = ""


def is_d1_narrow(verdict: AttributionVerdict) -> bool:
    """True when *verdict* fired the D1-narrow check — the only enforced check.

    Every call site in this issue uses this exact predicate to decide
    whether to file the value (design §9.1: "D1-narrow values are never
    filed on their target, in every mode, from child B onward").
    """
    return any(c.check_id == CHECK_D1_NARROW for c in verdict.checks)


def _is_d1_domain(verdict: AttributionVerdict) -> bool:
    """True when *verdict* fired the D1-domain check — never enforced.

    Design §17, decision 3: "Whole-domain relay entries stay observe-only
    until a narrowed list exists, because they over-deny real employees of
    the relay's domain." Unlike D1-narrow (always withheld) this check must
    never be withheld, in ANY mode including a literal ``enforce`` — see
    :func:`should_enforce_verdict`, which checks this BEFORE consulting a
    question class, so a D1-domain verdict can never be caught by
    ``enforce``'s own blanket grant or by an ``auto``-enforced class it
    would otherwise fall through to (:func:`question_class_for` has no
    trigger entry for ``D1-domain`` and would default it to
    ``role-unmatched``, which is exactly the accidental capture this
    ordering rules out).
    """
    return any(c.check_id == CHECK_D1_DOMAIN for c in verdict.checks)


def should_enforce_verdict(
    verdict: AttributionVerdict, context: AttributionContext
) -> bool:
    """True when *verdict* must be withheld from its target (issue athenaeum#2220).

    The one decision point every writer's enforce branch calls, so the
    "D1-narrow always, D1-domain never, otherwise gated by question class"
    rule (design §9.1, §17 decision 3) is expressed exactly once rather
    than re-derived at each of the five writer call sites:

    - D1-narrow is withheld in every mode (issue athenaeum#2210; unchanged
      here).
    - D1-domain is never withheld, in every mode (design §17 decision 3) --
      checked before disposition/question-class so it can never be
      accidentally swept into an enforced class.
    - Any other :data:`DISPOSITION_SUSPECT` verdict (D1-role, D2, D3, D4,
      C1-C3, in any combination) is withheld exactly when
      :func:`question_class_for` resolves it to a class in
      :attr:`AttributionContext.enforced_classes`.
    - :data:`DISPOSITION_PASS` is never withheld.

    A writer that withholds (return value ``True``) parks the suspect
    NON-shadow (``shadow=not should_enforce_verdict(...)``, mirroring the
    pre-existing D1-narrow idiom) and skips its own write; otherwise it
    parks shadow (when not a plain pass) and writes exactly as it does
    today.
    """
    if is_d1_narrow(verdict):
        return True
    if _is_d1_domain(verdict):
        return False
    if verdict.disposition != DISPOSITION_SUSPECT:
        return False
    return question_class_for(verdict.checks) in context.enforced_classes


@dataclass
class AttributionContext:
    """Indexes and config built once per run, passed to every seam call.

    Built by :func:`build_attribution_context`. Never constructed directly by
    a writer — the constructor is the one place the surface layout, the
    owner-address lift, and the non-personal pattern set come together
    (design §5.2).
    """

    contacts_root: Path
    excluded_index: "pii.ExcludedRecordIndex"
    entity_index: EntityIndex | None
    owner_uid: str
    #: Lowercased, trimmed owner aliases/name (issue athenaeum#2210 PR review,
    #: Seer finding): an owner configured WITHOUT a ``uid`` — emails/aliases
    #: only — would otherwise never match :attr:`owner_uid` on any target, so
    #: ``_check_d1``'s "is this the owner's own page" test would be False
    #: for every target including the owner's real one, and the owner's own
    #: address would be flagged D1-narrow non-personal even there. This set
    #: lets that test also match by name, the same ``owner_name``/
    #: ``owner_alias`` signal :func:`athenaeum.dedupe.owner_signal` already
    #: uses (simplified to an exact, case-folded match — this seam has only
    #: ``target_name``, not the full page metadata ``owner_signal`` reads).
    owner_name_aliases: frozenset[str]
    owner_addresses: frozenset[str]
    relay_local_prefixes: frozenset[str]
    operator_mailer_domains: frozenset[str]
    relay_domains: frozenset[str]
    value_key_secret: bytes = field(repr=False)
    #: Child C (athenaeum#2215) fields, appended here per the anchor
    #: discipline this issue's dispatch brief lays out (siblings editing
    #: this same module append their own fields after these, never
    #: reordering what is already here).
    #:
    #: :data:`BUILTIN_CONTEXT_LABELS` plus the operator's
    #: ``librarian.attribution.context_labels`` additions (design §5.2) --
    #: C3's "beside an attribution label" signal.
    context_labels: frozenset[str] = frozenset()
    #: C3's proximity window, in characters each side of a value occurrence
    #: (:func:`athenaeum.attribution_settings.resolve_attribution_context_window_chars`).
    context_window_chars: int = 200
    #: C1's inverted index: HMAC ``value_key`` (:func:`value_key_for`) to the
    #: uids whose wiki page BODY carries that value as a raw inline token.
    #: Built once per context by :func:`_build_child_c_indexes`.
    inline_elsewhere_index: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: C2/C3's person-name index: a name-derived form (a raw "first last"
    #: string, or one of the ``flast``/``first.last``/``firstlast``
    #: abbreviations) to the uids of every ``type: person`` page whose name
    #: or alias produces that form. Built once per context by
    #: :func:`_build_child_c_indexes`.
    person_name_index: dict[str, frozenset[str]] = field(default_factory=dict)
    #: Issue athenaeum#2219 (design §8.3): the store's wiki at :attr:`location`
    #: (its default wiki unless a caller names another),
    #: unconditionally (unlike :attr:`entity_index`, which is only built
    #: when that directory already exists) -- the calibration ledger and
    #: the attribution-threshold LEDGER OVERRIDE both live there, and both
    #: tolerate a not-yet-existing path (the sampler call site below checks
    #: ``.is_dir()`` itself; the ledger-override reader already returns
    #: ``None`` for a missing file). ``None`` only when a caller builds an
    #: :class:`AttributionContext` with no store at all, which
    #: no current constructor path does -- kept optional for forward
    #: compatibility rather than widening :func:`build_attribution_context`'s
    #: own required arguments. Carried as a store plus a location, never as a
    #: folder (athenaeum#3919).
    store: storage.StorageFacade | None = None
    #: The wiki location of :attr:`store` the calibration ledger belongs to;
    #: ``None`` is the default wiki.
    location: str | None = None
    #: Issue athenaeum#2220 (design §9.1/§9.3): the question classes that
    #: ENFORCE under this run's resolved ``librarian.attribution.mode`` --
    #: computed here by :func:`attribution_enforced_classes`, so every
    #: writer sharing THIS context object sees the same decision. Empty
    #: under ``observe``; every :data:`QUESTION_CLASSES` member under
    #: ``enforce``. See :func:`should_enforce_verdict`, the one place
    #: every writer consults this field.
    #:
    #: A demoted ``auto`` class's WARNING fires once per CALL to
    #: :func:`attribution_enforced_classes`, not once per run, UNLESS the
    #: caller building this context passes the same
    #: :class:`~athenaeum.pii.ExcludedRecordIndex` object across every
    #: context it builds in one run -- see
    #: :data:`_ATTRIBUTION_ENFORCED_CLASSES_CACHE` for which callers that
    #: is true for today and which it is not.
    enforced_classes: frozenset[str] = frozenset()
    #: The resolved config this context was built from. Read only to ask
    #: :func:`athenaeum.storage.discard_setting` whether a field is discarded
    #: (athenaeum#3168); ``None`` for a context built without one.
    config: dict[str, Any] | None = field(default=None, repr=False)
    #: The place the store issued for the contacts surface, when this context was
    #: built without a caller-supplied path (athenaeum#3526). ``None`` for a context
    #: built from a ``contacts_root`` path; :attr:`contacts_root` is its root either way.
    contacts_destination: "storage.Destination | None" = field(default=None, repr=False)
    #: What the writer of the note in work may read (:mod:`athenaeum.note_rights`).
    writer: NoteRights = ALL_RIGHTS
    #: Where the attribution files are (:func:`athenaeum.storage.attribution_place`).
    #: The contacts root, except when that is ``wiki/``: these files never go there. ``None``
    #: for a context made without :func:`build_attribution_context`.
    attribution_root: Path | None = None
    #: Why :attr:`value_key_secret` is empty, when the machine refused to write the key.
    value_key_refused: OSError | None = field(default=None, repr=False)

    @property
    def contacts_place(self) -> "storage.Destination | Path":
        """What the contact writers write under: the issued destination, else the path given."""
        if self.contacts_destination is not None:
            return self.contacts_destination
        return self.contacts_root

    @property
    def private_root(self) -> Path:
        """The folder of the attribution files: the key, the parked values, the ledgers."""
        return self.attribution_root if self.attribution_root is not None else self.contacts_root


def _attribution_key_path(contacts_root: Path) -> Path:
    return Path(contacts_root) / ATTRIBUTION_KEY_FILENAME


#: Errors a read of store content can raise besides ``OSError``: a refused name or location.
_READ_ERRORS = (OSError, UnicodeDecodeError, BackendKeyError, local.LocalRefusal)

#: Bounded retries for a read-modify-write that keeps losing the race to another writer.
_MAX_RMW_ATTEMPTS = 5


def _file_at(path: Path) -> tuple[Any, str]:
    """The directory view's ``files`` door for *path* and the file's name under it."""
    target = Path(path)
    return dir_view(target.parent).files, target.name


def _decode(raw: bytes) -> str:
    """UTF-8 text with ``\\r\\n`` and ``\\r`` read as ``\\n``, as a text-mode read gives it."""
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _read_text_at(path: Path) -> str | None:
    """The text of the file at *path*, or ``None`` when there is no such file.

    Raises what the read raises (``OSError``, a storage refusal, ``UnicodeDecodeError``).
    """
    raw = read_file(path)
    return None if raw is None else _decode(raw)


def _append_row(path: Path, row: dict[str, Any]) -> None:
    """Append *row* to the JSON-lines ledger at *path* as one durable line."""
    # The attribution log and memo are registered private (memo rows carry a verbatim quote).
    append_file(
        path,
        (json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8"),
        mode=0o600,
        whole_lines=True,
    )


def _read_modify_write(path: Path, plan: Callable[[str | None], str | None]) -> bool:
    """Rewrite the file at *path* from what it holds now; ``True`` when it was written.

    *plan* gets the current text (``None`` when the file is absent) and returns the
    new text, or ``None`` to write nothing. The write holds only while the file still
    has the version that was read; when it does not, the file is read again and
    *plan* runs against the fresh text (never a replay of the stale edit), up to
    ``_MAX_RMW_ATTEMPTS`` times, and then :class:`~athenaeum.storage.ConflictError`
    propagates. A refusal propagates at once.
    """
    files, name = _file_at(path)
    for attempt in range(_MAX_RMW_ATTEMPTS):
        found = files.meta(name)
        raw = files.read(name) if found is not None else None
        current = None if raw is None else _decode(raw)
        new_text = plan(current)
        if new_text is None:
            return False
        try:
            files.put(
                name,
                new_text.encode("utf-8"),
                expect=found.version if found is not None and raw is not None else None,
            )
            return True
        except ConflictError:
            if attempt == _MAX_RMW_ATTEMPTS - 1:
                raise
    return False  # pragma: no cover - the loop returns or raises


def _load_or_mint_value_key_secret(contacts_root: Path) -> bytes:
    """Read the per-deployment HMAC key, minting it on first use (design §4.3).

    *contacts_root* is the folder :func:`athenaeum.storage.attribution_place`
    answered, never the wiki. A 32-byte random key,
    written hex-encoded. Minting is idempotent under a race: if another
    process already wrote the file by the time this one goes to write, the
    file on disk — not this process's freshly generated bytes — wins, so two
    processes started at once still agree on one key (:func:`value_key_for`
    must be STABLE across a deployment's whole lifetime, not just within one
    process). A key that is there and cannot be used is never replaced
    (:func:`athenaeum.storage.read_attribution_key`).
    """
    present = storage.read_attribution_key(contacts_root)
    if present is not None:
        return present
    path = _attribution_key_path(contacts_root)
    files, name = _file_at(path)
    minted = os.urandom(32)
    try:
        files.put(name, (minted.hex() + "\n").encode("utf-8"), expect=None, mode=0o600)
    except ConflictError:
        pass  # another process minted first: its key wins, read back below
    except OSError as exc:
        if not is_machine_failure(exc):
            raise
        # athenaeum#4596: name the folder that refused, and what to do about it.
        folder = next((p for p in path.parents if dir_view(p).present()), path.parent)
        raise OSError(
            exc.errno,
            f"the store's key cannot be made ({exc.strerror}): let athenaeum write in this folder",
            str(folder),
        ) from exc
    # Read back what is on disk rather than trust the bytes in memory: that keeps the key
    # stable across a race, not only within this process.
    kept = storage.read_attribution_key(contacts_root)
    if kept is None:
        raise storage.AttributionKeyError(path, "it was removed as soon as it was written")
    return kept


def _secret_in(
    store: storage.StorageFacade, config: dict[str, Any] | None, root: Path
) -> bytes:
    """The key in *root*, made when there is none; ``b""`` while its location is away, or the
    key has to be moved there first: a second key must never be made beside that one
    (athenaeum#4580). What needs it then waits."""
    try:
        if storage.read_attribution_key(root) is None:
            storage.require_no_key_elsewhere(store, config)
        return _load_or_mint_value_key_secret(root)
    except storage.PrivateStoreAway:
        return b""


def _key_or_refusal(
    store: storage.StorageFacade, config: dict[str, Any] | None, root: Path
) -> tuple[bytes, OSError | None]:
    """:func:`_secret_in` for a context: when the machine refuses to write the key, ``b""``
    and the refusal, so that only what needs the key fails (athenaeum#4596)."""
    try:
        return _secret_in(store, config, root), None
    except OSError as exc:
        if not is_machine_failure(exc):
            raise
        log.error("%s. Notes that need the key stay in raw/; the others are compiled", exc)
        return b"", exc


def recorded_value_key(
    store: storage.StorageFacade, config: dict[str, Any] | None
) -> storage.ValueKey | None:
    """The store's key for the decisions already recorded; ``None`` when there is none that
    can be used. Unlike :func:`build_attribution_context` it mints none (athenaeum#4003).
    """

    def load() -> bytes:
        destination = storage.record_destination(
            store, config, page_type=pii.PII_ENTITY_CLASS
        )
        place = storage.attribution_place(
            store, config, surface_class=pii.PII_ENTITY_CLASS, given=destination
        )
        root = place.root if isinstance(place, storage.Destination) else place
        present = storage.read_attribution_key(root)
        if present is None:
            raise ValueError("no key has been made")
        return present

    return storage.open_value_key(load)


def require_usable_key(store: storage.StorageFacade, config: dict[str, Any] | None) -> None:
    """Raise :class:`~athenaeum.storage.AttributionKeyError` when *store* has a key that
    *this* caller cannot use. Makes none. For a run, which would otherwise fail one note
    after another."""
    place = storage.attribution_roots_for_read(store, config, surface_class=pii.PII_ENTITY_CLASS)
    try:
        storage.read_attribution_key(place[0])
    except storage.AccessDenied as exc:
        raise storage.AttributionKeyError(
            _attribution_key_path(place[0]), f"this caller may not read it ({exc})"
        ) from exc


def value_key_secret_of(store: storage.StorageFacade, config: dict[str, Any] | None) -> bytes:
    """The deployment's key alone, minted when there is none, without the indexes of a whole
    :class:`AttributionContext`."""
    if config is None:
        config = storage.own_config(store)
    place = storage.attribution_place(store, config, surface_class=pii.PII_ENTITY_CLASS)
    root = place.root if isinstance(place, storage.Destination) else place
    return _secret_in(store, config, root)


def raise_key_refusal(context: AttributionContext) -> None:
    """Raise what kept the store's key from being written; nothing when nothing did."""
    refused = context.value_key_refused
    if refused is not None:  # a new one each time: a caller notes things on it
        raise OSError(refused.errno, refused.strerror, refused.filename)


def value_key_for(context: AttributionContext, value: str) -> str:
    """The keyed hash of *value* for logs and suspect filenames (design §4.3).

    An HMAC-SHA256 of the normalized value under the per-deployment key
    (:func:`_load_or_mint_value_key_secret`) — never a plain hash, which a
    dictionary attack could reverse for a common email/phone shape. Stable
    for the lifetime of one deployment's key; never derivable from the
    attribution log alone.

    Raises :class:`~athenaeum.storage.PrivateStoreAway` when the key is on a disk that is not
    connected, and ``OSError`` when it could not be written where it belongs.
    """
    if not context.value_key_secret:
        raise_key_refusal(context)
        raise storage.PrivateStoreAway(
            "the store's key is in a private location that is not there, so nothing can be "
            "decided about a value"
        )
    normalized = contact_patterns.normalize_identifier(value)
    digest = hmac.new(context.value_key_secret, normalized.encode("utf-8"), hashlib.sha256)
    return digest.hexdigest()


def build_attribution_context(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    *,
    excluded_index: "pii.ExcludedRecordIndex | None" = None,
    entity_index: EntityIndex | None = None,
    contacts_root: "storage.Destination | Path | None" = None,
    owner: dict[str, Any] | None = None,
) -> AttributionContext:
    """Build an :class:`AttributionContext`, once per run (design §5.2).

    *excluded_index* / *entity_index* let a caller that already built one of
    these for its own pass (the librarian compile loop, a corrections batch)
    pass it in rather than pay a second O(corpus) scan — the design's own
    wording ("built once per run, or once per CLI invocation") is satisfied
    either way. A CLI migration with neither builds both itself, matching the
    single-constructor call shape design §5.2 shows:
    ``pii.build_attribution_context(store, config)``.

    *contacts_root* / *owner* (issue athenaeum#2210 PR review, Seer finding)
    let a caller that has ALREADY resolved these — :func:`athenaeum.dedupe.
    merge_duplicate_persons` takes a pre-resolved ``owner`` dict and a
    pre-resolved ``contacts_root`` (a path, or a destination the store issued) and
    carries no ``config`` dict to re-derive either from — pass them straight
    through, bypassing :func:`athenaeum.owner_settings.resolve_owner` and the store's
    destination for the contacts surface. *config* still supplies the three
    ``librarian.attribution.*`` extras (``None`` beside a *contacts_root* yields the
    built-ins only). A caller that gives neither gets the store's own config, so its
    records, key and parked values go where every other caller's do.

    Attribution files an earlier version left in ``wiki/`` are moved first, before a key
    could be minted beside them.
    """
    if config is None and contacts_root is None:
        config = storage.own_config(store)
    # The default place is the one the store issues for the contacts surface; a caller
    # that already holds a destination or a path hands it in.
    contacts_destination: storage.Destination | None
    if contacts_root is None:
        contacts_destination = storage.record_destination(
            store, config, page_type=pii.PII_ENTITY_CLASS
        )
    elif isinstance(contacts_root, storage.Destination):
        contacts_destination = contacts_root
    else:
        contacts_destination = None
    resolved_contacts_root = (
        contacts_destination.root
        if contacts_destination is not None
        else Path(cast("Path", contacts_root))
    )
    idx = (
        excluded_index
        if excluded_index is not None
        else pii.ExcludedRecordIndex(resolved_contacts_root, filing=True)
    )
    resolved_wiki_root = store.directory("wiki")
    ent_idx = entity_index
    if ent_idx is None:
        if local.probe(resolved_wiki_root).is_dir:
            ent_idx = load_entity_index(
                store, reader=store.content_reader()
            )
    resolved_owner = owner if owner is not None else owner_settings.resolve_owner(config)
    owner_uid = str((resolved_owner or {}).get("uid") or "")
    owner_addrs = frozenset(owner_settings.owner_addresses(resolved_owner))
    owner_name_aliases: set[str] = set()
    if resolved_owner:
        for alias in resolved_owner.get("aliases") or []:
            cleaned = str(alias).strip().lower()
            if cleaned:
                owner_name_aliases.add(cleaned)
    place = storage.attribution_place(
        store,
        config,
        surface_class=pii.PII_ENTITY_CLASS,
        given=contacts_destination or resolved_contacts_root,
    )
    attribution_root = place.root if isinstance(place, storage.Destination) else place
    value_key_secret, value_key_refused = _key_or_refusal(store, config, attribution_root)
    inline_elsewhere_index, person_name_index = _cached_child_c_indexes(ent_idx, value_key_secret)
    return AttributionContext(
        contacts_root=resolved_contacts_root,
        excluded_index=idx,
        entity_index=ent_idx,
        owner_uid=owner_uid,
        owner_name_aliases=frozenset(owner_name_aliases),
        owner_addresses=owner_addrs,
        relay_local_prefixes=BUILTIN_RELAY_LOCAL_PREFIXES
        | attribution_settings.resolve_relay_local_prefixes(config),
        operator_mailer_domains=attribution_settings.resolve_operator_mailer_domains(config),
        relay_domains=attribution_settings.resolve_relay_domains(config),
        value_key_secret=value_key_secret,
        value_key_refused=value_key_refused,
        context_labels=BUILTIN_CONTEXT_LABELS
        | attribution_settings.resolve_attribution_context_labels(config),
        context_window_chars=attribution_settings.resolve_attribution_context_window_chars(config),
        inline_elsewhere_index=inline_elsewhere_index,
        person_name_index=person_name_index,
        store=store,
        enforced_classes=attribution_enforced_classes(
            config, attribution_root, excluded_index=idx
        ),
        config=config,
        contacts_destination=contacts_destination,
        attribution_root=attribution_root,
    )


def _key_root(store: storage.StorageFacade, config: dict[str, Any] | None) -> Path:
    roots = storage.attribution_roots_for_read(store, config, surface_class=pii.PII_ENTITY_CLASS)
    return roots[0]


def stored_key(store: storage.StorageFacade, config: dict[str, Any] | None) -> bytes | None:
    """The key of *store*, or ``None`` when it has none that this caller can use. Makes none."""
    try:
        return storage.read_attribution_key(_key_root(store, config))
    except (OSError, ValueError, storage.AccessDenied, storage.AttributionKeyError):
        return None


def value_context(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    *,
    location: str | None = None,
    make_key: bool = True,
) -> AttributionContext | None:
    """A context that says which values were decided about, and nothing about whose they are.

    For text that is not a page (:mod:`athenaeum.queue_privacy`): no page and no contact
    record is read. Without *make_key* nothing is written or moved, and the answer is
    ``None`` when the store has no key that can be used.
    """
    dest = storage.record_destination(store, config, page_type=pii.PII_ENTITY_CLASS)
    if make_key:
        place = storage.attribution_place(
            store, config, surface_class=pii.PII_ENTITY_CLASS, given=dest
        )
        root = place.root if isinstance(place, storage.Destination) else place
        secret, refused = _key_or_refusal(store, config, root)
    else:
        found = stored_key(store, config)
        if found is None:
            return None
        root = _key_root(store, config)
        secret, refused = found, None
    return AttributionContext(
        contacts_root=dest.root,
        excluded_index=pii.ExcludedRecordIndex(dest.root, filing=True),
        entity_index=None,
        owner_uid="",
        owner_name_aliases=frozenset(),
        owner_addresses=frozenset(),
        relay_local_prefixes=frozenset(),
        operator_mailer_domains=frozenset(),
        relay_domains=frozenset(),
        value_key_secret=secret,
        value_key_refused=refused,
        store=store,
        location=location,
        config=config,
        contacts_destination=dest,
        attribution_root=root,
    )


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def _holder_uids(context: AttributionContext, value: str) -> tuple[str, ...]:
    """Distinct uids whose contact record already lists *value* (design D2/D4).

    Walks :class:`athenaeum.pii.ExcludedRecordIndex` exactly as
    :func:`athenaeum.pii.record_observed_contact_value` already does,
    deduped by uid (several records for one uid are one person described
    twice, not several holders). First-seen order.
    """
    uids: list[str] = []
    for path in context.excluded_index.all_by_identifier(value):
        found = pii.uid_on_record(path)
        if found and found not in uids:
            uids.append(found)
    return tuple(uids)


def _has_live_page(context: AttributionContext, uid: str) -> bool:
    """True when *uid* resolves to a live wiki page (design D2's "no live page
    does not count"). With no :class:`EntityIndex` available, every uid
    counts as live — the conservative default that never manufactures a
    false D2 hit out of a context this issue's callers always supply one
    for, but a bare unit test exercising the checks without one still runs.
    """
    if context.entity_index is None:
        return True
    return context.entity_index.get_by_uid(uid) is not None


def _target_own_domains(context: AttributionContext, target_uid: str) -> frozenset[str]:
    """Domains already on *target_uid*'s own contact record, if it has one.

    The reversible default this issue picks for D1-role's "matches the
    target's own ... domain" (design §5.1): the design also offers
    "employer domain", which this issue does not have a deterministic
    source for (no employer/company-link field is in scope here) — so only
    the target's own already-recorded domains are consulted. Role addresses
    this misses still fall to ``suspect``, never ``non-personal``, so the
    gap costs an observe-only false suspect, not a misfile.
    """
    if not target_uid:
        return frozenset()
    record_path = context.excluded_index.by_uid(target_uid)
    if record_path is None:
        return frozenset()
    meta = pii.read_bounce_record(record_path)
    domains = {_local_and_domain(ident)[1] for ident in pii.identifiers_on_record(meta)}
    domains.discard("")
    return frozenset(domains)


def _check_d1(
    value: str,
    *,
    target_uid: str,
    target_name: str | None,
    target_type: str | None,
    context: AttributionContext,
) -> CheckEvidence | None:
    """D1: non-personal identifier, two tiers plus the role-local-part branch."""
    local, domain = _local_and_domain(value)
    normalized = contact_patterns.normalize_identifier(value)
    is_owner_page = (bool(context.owner_uid) and target_uid == context.owner_uid) or (
        target_name is not None
        and target_name.strip().lower() in context.owner_name_aliases
    )

    if pii.is_service_address(normalized):
        return CheckEvidence(check_id=CHECK_D1_NARROW, label="service-address")

    if not is_owner_page:
        for prefix in context.relay_local_prefixes:
            if local.startswith(prefix):
                return CheckEvidence(check_id=CHECK_D1_NARROW, label=f"relay-local-prefix:{prefix}")
        if normalized in context.owner_addresses:
            return CheckEvidence(check_id=CHECK_D1_NARROW, label="operator-address")
        if domain and domain in context.operator_mailer_domains:
            return CheckEvidence(check_id=CHECK_D1_NARROW, label=f"operator-mailer-domain:{domain}")

    if domain and domain in context.relay_domains:
        return CheckEvidence(check_id=CHECK_D1_DOMAIN, label=f"relay-domain:{domain}")

    if local in ROLE_LOCAL_PARTS:
        if target_type is not None and target_type != "person":
            return None  # role addresses on a non-person target pass
        if domain and domain in _target_own_domains(context, target_uid):
            return None  # matches a domain already on the target's own record
        return CheckEvidence(check_id=CHECK_D1_ROLE, label=f"role-local-part:{local}")

    return None


# ---------------------------------------------------------------------------
# Context checks C1-C3 (athenaeum#2215)
# ---------------------------------------------------------------------------


def _hmac_value_key(secret: bytes, normalized_value: str) -> str:
    """The same keyed hash :func:`value_key_for` computes, taking the raw
    secret directly.

    Duplicated rather than shared because :func:`_build_child_c_indexes`
    runs DURING :func:`build_attribution_context`, before any
    :class:`AttributionContext` exists for :func:`value_key_for` to take —
    there is no context yet to pass it. Both read the same two lines of
    :mod:`hmac`; kept in sync by inspection, not by a shared call, since
    neither is expected to change independent of the other.
    """
    return hmac.new(secret, normalized_value.encode("utf-8"), hashlib.sha256).hexdigest()


def _person_name_forms(name: str) -> frozenset[str]:
    """Candidate local-part-equivalent forms for *name* (design §5.1, C2).

    Returns the empty set for a single-token name (no first/last split to
    abbreviate — design: "A local part with no name signal passes", and a
    single word can never produce ``flast``/``first.last``/``firstlast``).
    For a multi-token name, the LAST token is the surname and only the
    FIRST and last tokens feed the abbreviations — a middle name is dropped
    from ``flast``/``first.last``/``firstlast`` exactly as a real email
    local part normally would be, but is still part of the raw ``spaced``
    form so a full ``"first middle last"`` value is still recognized
    verbatim. All forms are lowercased; none contains the original
    whitespace-insensitive casing.
    """
    tokens = [t for t in re.split(r"\s+", name.strip()) if t]
    if len(tokens) < 2:
        return frozenset()
    first, last = tokens[0], tokens[-1]
    spaced = " ".join(tokens).lower()
    collapsed_full = "".join(tokens).lower()
    flast = (first[0] + last).lower()
    first_dot_last = f"{first}.{last}".lower()
    first_last = f"{first}{last}".lower()
    return frozenset({spaced, collapsed_full, flast, first_dot_last, first_last})


#: ``path -> ((stat, secret), (value keys, name forms))``. Holds keyed hashes
#: and name forms, never a value read off a page.
PageScans = dict[Path, tuple[tuple[object, ...], "tuple[tuple[str, ...], tuple[str, ...]]"]]

_PAGE_SCANS: "ContextVar[PageScans | None]" = ContextVar(
    "athenaeum_attribution_page_scans", default=None
)


@contextmanager
def reusing_page_scans(memo: PageScans) -> Iterator[None]:
    """Let a context built inside the block re-read only changed pages.

    For a pass that rebuilds its context after its own writes
    (athenaeum#4197). *memo* is filled and kept by the caller.
    """
    token = _PAGE_SCANS.set(memo)
    try:
        yield
    finally:
        _PAGE_SCANS.reset(token)


def _page_scan(
    path: Path, value_key_secret: bytes, memo: PageScans | None
) -> "tuple[tuple[str, ...], tuple[str, ...]] | None":
    """What one page adds to the C1 and C2/C3 indexes; ``None`` if unreadable."""
    stamp: tuple[object, ...] | None = None
    if memo is not None:
        seen = local.probe(path)
        if seen.exists:
            stamp = (seen.mtime_ns, seen.ctime_ns, seen.size, seen.ino, value_key_secret)
            prior = memo.get(path)
            if prior is not None and prior[0] == stamp:
                return prior[1]
    try:
        text = _read_text_at(path)
    except _READ_ERRORS:
        return None
    if text is None:
        return None
    meta, body = parse_frontmatter(text)

    # C1: every email/phone-shaped token in the page BODY (never
    # frontmatter — a page's own declared contact fields are not an
    # "inline elsewhere" leak).
    value_keys = tuple(
        _hmac_value_key(value_key_secret, contact_patterns.normalize_identifier(token))
        for token in contact_patterns.find_inline_emails(body) + pii.find_inline_phones(body)
    )

    # C2/C3: person-name forms, person pages only.
    name_forms: list[str] = []
    if resolve_page_type(meta) == "person":
        name_raw = meta.get("name") if isinstance(meta, dict) else None
        display_names = [str(name_raw)] if name_raw else []
        aliases_raw = meta.get("aliases") if isinstance(meta, dict) else None
        if isinstance(aliases_raw, list):
            display_names.extend(str(a) for a in aliases_raw if a)
        for display_name in display_names:
            name_forms.extend(_person_name_forms(display_name))

    found = (value_keys, tuple(name_forms))
    if memo is not None and stamp is not None:
        memo[path] = (stamp, found)
    return found


def _build_child_c_indexes(
    entity_index: EntityIndex | None,
    value_key_secret: bytes,
) -> tuple[dict[str, tuple[str, ...]], dict[str, frozenset[str]]]:
    """Build C1's inline-elsewhere index and C2/C3's person-name index.

    ONE combined pass over every uid'd wiki page (design §5.1: "built once
    per run from the same scan the PII lint performs"), so the two indexes
    the design calls out for child C share the single O(corpus) read rather
    than paying it twice. Reads ``entity_index._by_uid`` directly — the same
    private-attribute access :mod:`athenaeum.mcp_server` already uses to
    walk every indexed page by uid; :class:`athenaeum.models.EntityIndex`
    has no public "every (uid, path)" iterator (:meth:`pages_of_type` is
    type-scoped, :meth:`items` walks name/alias keys with one entry per
    alias, duplicating uids).

    With no *entity_index* (a bare unit test exercising the D-checks without
    one, or a knowledge root with no ``wiki/`` dir yet), returns two empty
    dicts — the same conservative "nothing fires" default
    :func:`_has_live_page` picks for D2.

    The inline-elsewhere index is keyed by the HMAC ``value_key``
    (:func:`_hmac_value_key`), never the raw value, so a token this builder
    reads off a page body never lands in the index as plaintext.

    The person-name index is built ONLY from ``type: person`` pages — a
    company's name is D3's concern, not C2/C3's "another known PERSON"
    signal.
    """
    inline_index: dict[str, list[str]] = {}
    name_index: dict[str, set[str]] = {}
    if entity_index is None:
        return {}, {}

    memo = _PAGE_SCANS.get()
    for uid, path in entity_index._by_uid.items():
        found = _page_scan(path, value_key_secret, memo)
        if found is None:
            continue
        value_keys, name_forms = found
        for key in value_keys:
            holders = inline_index.setdefault(key, [])
            if uid not in holders:
                holders.append(uid)

        for form in name_forms:
            name_index.setdefault(form, set()).add(uid)

    frozen_inline = {key: tuple(uids) for key, uids in inline_index.items()}
    frozen_names = {form: frozenset(uids) for form, uids in name_index.items()}
    return frozen_inline, frozen_names


#: Memoizes :func:`_build_child_c_indexes`'s result against the IDENTITY of
#: the :class:`EntityIndex` object a caller handed to
#: :func:`build_attribution_context` (PR review finding, issue
#: athenaeum#2258). Keyed on identity, never on the knowledge-root path or
#: wall-clock time: a caller handing in the SAME ``EntityIndex`` object is
#: vouching that the corpus it describes has not moved since that index was
#: built, so reusing the cached scan is safe; a caller that builds a FRESH
#: ``EntityIndex`` gets a fresh scan, because the corpus genuinely may have
#: changed, and a stale C1 index would produce a silently missed or
#: spurious suspect -- far worse than the scan it would have saved.
#:
#: Every caller in this codebase resolves ``value_key_secret`` from the
#: SAME ``contacts_root`` as the ``entity_index`` it hands in, so identity
#: on the index implies the same secret TODAY -- but that is a convention,
#: not something this cache can take on faith: a violation would silently
#: hand back an index whose ``value_key``s were hashed under a DIFFERENT
#: HMAC key, which no caller could ever detect from the result shape alone
#: (issue athenaeum#2258 PR review, second round). So the secret rides
#: alongside the cached pair and is checked on every hit
#: (:func:`_cached_child_c_indexes`) -- a mismatch is treated as a cache
#: miss and rebuilt, never raised, turning a silent-wrong-answer failure
#: mode into a self-correcting one for the cost of one ``bytes`` comparison.
#:
#: A :class:`weakref.WeakKeyDictionary`, not a plain module-level dict, so
#: this never pins (leaks) an ``EntityIndex`` the rest of the process has
#: already let go of across a long-running process.
_ChildCIndexes = tuple[dict[str, tuple[str, ...]], dict[str, frozenset[str]]]
_CHILD_C_INDEX_CACHE: "weakref.WeakKeyDictionary[EntityIndex, tuple[bytes, _ChildCIndexes]]" = (
    weakref.WeakKeyDictionary()
)


def _cached_child_c_indexes(
    entity_index: EntityIndex | None,
    value_key_secret: bytes,
) -> tuple[dict[str, tuple[str, ...]], dict[str, frozenset[str]]]:
    """:func:`_build_child_c_indexes`, memoized per *entity_index* identity.

    The ONLY seam :func:`build_attribution_context` calls — several of this
    seam's own callers construct a context once per record/batch-file
    rather than once per run, passing in an *already-built* ``entity_index``
    specifically so that reuse is cheap (see e.g. ``answer_ingest.py``'s
    ``_apply_field_correction`` and ``corrections.py``'s
    ``process_batch_file``); without this memo, every one of those calls
    would re-scan the whole corpus's page bodies, turning a per-record loop
    into an O(corpus)-per-record one (issue athenaeum#2258 PR review). With
    no *entity_index* at all, there is nothing to key a cache on and this
    is simply :func:`_build_child_c_indexes`'s own already-cheap empty-dict
    path -- no cache lookup is attempted.

    A cache hit whose stored *value_key_secret* does not match the one this
    call resolved is treated exactly like a cache miss: rebuilt, and the
    cache entry replaced. The index this seam built the C1 index's keys
    under was wrong under the NEW secret, so returning it would mean a
    hashed value this call can never match, or a hashed value that
    collides with a different plaintext under the new key — either way a
    silently wrong C1 answer. See :data:`_CHILD_C_INDEX_CACHE` for why this
    is checked rather than merely documented as an invariant.
    """
    if entity_index is None:
        return _build_child_c_indexes(entity_index, value_key_secret)
    cached = _CHILD_C_INDEX_CACHE.get(entity_index)
    if cached is not None:
        cached_secret, cached_indexes = cached
        if cached_secret == value_key_secret:
            return cached_indexes
    built = _build_child_c_indexes(entity_index, value_key_secret)
    _CHILD_C_INDEX_CACHE[entity_index] = (value_key_secret, built)
    return built


def _check_c1(
    value_key: str,
    *,
    target_uid: str,
    context: AttributionContext,
) -> CheckEvidence | None:
    """C1: the value is inline on another uid's page body (design §5.1)."""
    holders = tuple(
        u for u in context.inline_elsewhere_index.get(value_key, ()) if u != target_uid
    )
    if not holders:
        return None
    return CheckEvidence(check_id=CHECK_C1_INLINE_ELSEWHERE, uids=holders)


def _check_c2(
    value: str,
    *,
    target_uid: str,
    context: AttributionContext,
) -> CheckEvidence | None:
    """C2: the local part names a different known person (design §5.1).

    Inert for a value with no ``@`` (a phone number): there is no local
    part to carry a name signal. Checks the local part BOTH as extracted
    (so ``jane.smith`` matches the ``first.last`` form literally) and with
    ``.``/``_``/``-`` collapsed out (so it also matches ``flast``/
    ``firstlast``). A first-name-only local part never matches because
    :func:`_person_name_forms` never emits a bare-first-name form at all —
    there is no key for it to hit.

    "Does not match the target's name or aliases" (design) and "a local
    part matching BOTH the target and someone else passes" (issue AC) are
    the SAME rule applied to one matched-uid set: if the target's own uid
    is among the forms matched, this passes outright, regardless of who
    else also matched.
    """
    local, domain = _local_and_domain(value)
    if not domain:
        return None  # not email-shaped; no local-part name signal applies
    local_collapsed = local.replace(".", "").replace("_", "").replace("-", "")
    if not local_collapsed:
        return None

    matched: list[str] = []
    for form in (local, local_collapsed):
        for uid in context.person_name_index.get(form, ()):
            if uid not in matched:
                matched.append(uid)
    if not matched:
        return None
    if target_uid in matched:
        return None  # matches the target's own name/alias (also matching
        # someone else does not change that — issue AC: "both match" passes)
    return CheckEvidence(check_id=CHECK_C2_LOCAL_PART_NAMES_OTHER, uids=tuple(matched))


def _extract_source_candidate_path(
    source_ref: str | dict[str, Any] | None,
) -> Path | None:
    """Pull the path *source_ref* names, without touching the filesystem.

    ``source_ref`` is deliberately loose at this seam's call sites (design
    §4.1): a bare path string (:mod:`athenaeum.storage_migrate`'s
    ``str(page_path)``), or a structured mapping carrying a ``path``/``ref``
    key. This names EXACTLY that path, as given (absolute, or relative to
    the process's current directory, same as any other string path this
    codebase opens directly) -- it does not search ``raw/`` or ``wiki/`` for
    a same-named file under a different root, because :attr:`context.
    contacts_root` is, by design, independently operator-configurable
    (:func:`athenaeum.pii.excluded_surface_root`) and so cannot be walked
    back to a ``knowledge_root`` this function could trust in general.

    Returns ``None`` for no *source_ref* or an unrecognized shape. Split out
    from :func:`_resolve_source_text` (which actually reads the file) so
    :func:`_check_c3`'s self-citation guard can compare the CANDIDATE path
    against the target's own page before deciding whether to read anything.
    """
    candidate: str | None = None
    if isinstance(source_ref, dict):
        for key in ("path", "ref", "file"):
            raw = source_ref.get(key)
            if isinstance(raw, str) and raw.strip():
                candidate = raw.strip()
                break
    elif isinstance(source_ref, str):
        candidate = source_ref.strip()
    if not candidate:
        return None
    return Path(candidate)


def _resolve_source_text(path: Path) -> str | None:
    """Best-effort read of *path* (C3).

    Returns ``None`` for anything that does not resolve to an existing,
    UTF-8-readable file: a path that no longer exists, or one this process
    cannot read as text. This is C3's "source missing" branch (design §17
    risk 3: "absence of a source is not evidence") — never treated as a hit.
    """
    try:
        return _read_text_at(path)
    except _READ_ERRORS:
        return None


def _same_file(a: Path, b: Path) -> bool:
    """True when *a* and *b* name the same file on disk.

    Compares RESOLVED paths (falling back to ``absolute()`` when a path
    does not exist, e.g. a still-uncommitted write), not raw strings, so a
    relative-vs-absolute or symlinked spelling of the same file still
    counts as the same file (athenaeum#2215 self-citation guard,
    :func:`_check_c3`).
    """

    def _norm(p: Path) -> Path:
        try:
            return local.probe(p).resolved
        except OSError:  # pragma: no cover - defensive (unresolvable path)
            return p.absolute()

    return _norm(a) == _norm(b)


def _value_occurrences(source_text: str, value: str) -> list[tuple[int, int]]:
    """Every ``(start, end)`` span where *value* appears in *source_text*.

    Reuses :func:`athenaeum.contact_patterns.find_inline_emails` /
    :func:`athenaeum.pii.find_inline_phones` to decide WHETHER *value*
    appears at all (the same token detectors the PII lint and C1 use, per
    the issue body), then locates every verbatim occurrence of each
    matching token's own exact text for position. An empty result is C3's
    "value is absent from it" branch.
    """
    normalized_value = contact_patterns.normalize_identifier(value)
    tokens = contact_patterns.find_inline_emails(source_text) + pii.find_inline_phones(source_text)
    positions: list[tuple[int, int]] = []
    for token in tokens:
        if contact_patterns.normalize_identifier(token) != normalized_value:
            continue
        for m in re.finditer(re.escape(token), source_text):
            positions.append((m.start(), m.end()))
    return positions


def _quoted_block_label_hit(source_text: str, window_start: int, window_text: str) -> bool:
    """True when *window_text* carries :data:`QUOTED_BLOCK_LABEL` on a line
    that is itself a quoted-block line (starts with ``>`` after stripping
    leading whitespace) in *source_text* as a whole."""
    for m in re.finditer(re.escape(QUOTED_BLOCK_LABEL), window_text, re.IGNORECASE):
        abs_pos = window_start + m.start()
        line_start = source_text.rfind("\n", 0, abs_pos) + 1
        line_end = source_text.find("\n", abs_pos)
        if line_end == -1:
            line_end = len(source_text)
        if source_text[line_start:line_end].lstrip().startswith(">"):
            return True
    return False


def _name_proximity_hit(
    lowered_window: str, context: AttributionContext, target_uid: str
) -> str | None:
    """A non-target person uid whose raw "first [middle] last" name form
    (the person-name index's only SPACED keys — the abbreviated forms are
    deliberately excluded here, since ``jsmith`` turning up inside ordinary
    prose is not the same signal as a full name turning up) appears as a
    substring of *lowered_window*. ``None`` when no such form appears."""
    for form, uids in context.person_name_index.items():
        if " " not in form:
            continue
        others = tuple(u for u in uids if u != target_uid)
        if not others:
            continue
        if form in lowered_window:
            return others[0]
    return None


def _check_c3(
    value: str,
    *,
    target_uid: str,
    source_ref: str | dict[str, Any] | None,
    context: AttributionContext,
) -> CheckEvidence | None:
    """C3: source context (design §5.1; §17 risk 3 for the missing-source case).

    **Self-citation guard (athenaeum#2215, implementation-time decision —
    reversible, since the design doc does not state it literally).** Does
    NOT fire when *source_ref* resolves to the TARGET's own entity page.
    The reason in one line: a record is not context evidence about itself.
    Concretely: the ``pii-migration`` writer (:mod:`athenaeum.
    storage_migrate`) passes the page being migrated as that very value's
    own ``source_ref``, so without this guard, any OTHER value already on
    that same short page (the target's own address, the target's own
    phone number) gets measured against whatever label or name happens to
    sit elsewhere on that page and gets wrongly flagged -- a false
    positive by construction, since nothing EXTERNAL to the page was ever
    consulted. The guard is deliberately narrow: a *source_ref* that
    resolves to a DIFFERENT uid's page still runs every check below
    normally -- a value sitting next to an attribution label or a name on
    someone ELSE's page is exactly the evidence this check exists to find.
    """
    candidate_path = _extract_source_candidate_path(source_ref)
    if candidate_path is None:
        return None

    if context.entity_index is not None:
        target_page = context.entity_index.get_by_uid(target_uid)
        if target_page is not None and _same_file(candidate_path, target_page):
            return None  # self-citation: not context evidence about itself

    source_text = _resolve_source_text(candidate_path)
    if source_text is None:
        return None  # absence of a source is not evidence

    occurrences = _value_occurrences(source_text, value)
    if not occurrences:
        return CheckEvidence(check_id=CHECK_C3_SOURCE_CONTEXT, label="value-absent")

    window_chars = context.context_window_chars
    for start, end in occurrences:
        window_start = max(0, start - window_chars)
        window_end = min(len(source_text), end + window_chars)
        window_text = source_text[window_start:window_end]
        lowered_window = window_text.lower()

        for label in context.context_labels:
            if label in lowered_window:
                return CheckEvidence(check_id=CHECK_C3_SOURCE_CONTEXT, label=f"label:{label}")

        if QUOTED_BLOCK_LABEL in lowered_window and _quoted_block_label_hit(
            source_text, window_start, window_text
        ):
            return CheckEvidence(
                check_id=CHECK_C3_SOURCE_CONTEXT, label=f"label:{QUOTED_BLOCK_LABEL}"
            )

        other_uid = _name_proximity_hit(lowered_window, context, target_uid)
        if other_uid is not None:
            return CheckEvidence(
                check_id=CHECK_C3_SOURCE_CONTEXT, uids=(other_uid,), label="name-proximity"
            )

    return None


def resolve_source_value_presence(
    source_ref: str | dict[str, Any] | None, value: str
) -> bool | None:
    """Whether *value* occurs in the raw text *source_ref* names (issue athenaeum#2218).

    ``None`` when *source_ref* names no readable path — "absence of a
    source is not evidence" (design §17 risk 3), the same posture
    :func:`_check_c3` takes for its own "value-absent" branch. Otherwise
    ``True``/``False`` for whether the normalized *value* occurs in that
    text, computed via the exact same :func:`_extract_source_candidate_path`
    / :func:`_resolve_source_text` / :func:`_value_occurrences` C3 already
    uses, so "does this source contain the value" is answered identically
    everywhere it is asked rather than re-derived. This is the public
    half of that machinery: :mod:`athenaeum.contact_surface_lint`'s
    ``observed_source_mismatch`` report (design §10.4 — "``observed``
    values whose cited source still exists and does not contain the
    value") is the second caller, and it has no verdict/target/context to
    run the full seam over just to ask this one question.
    """
    path = _extract_source_candidate_path(source_ref)
    if path is None:
        return None
    text = _resolve_source_text(path)
    if text is None:
        return None
    return bool(_value_occurrences(text, value))


def check_contact_attribution(
    value: str,
    *,
    target_uid: str,
    target_name: str | None,
    target_type: str | None,
    source_ref: str | dict[str, Any] | None,
    writer: str,
    context: AttributionContext,
) -> AttributionVerdict:
    """The seam (design §4.1). Pure apart from appending to the attribution log.

    Runs D1-D4 cheapest first. A ``non-personal`` D1 result stops the run
    (no D2-D4 call). A ``suspect`` result from ANY check does not stop the
    run: every remaining check still runs, so later escalation sees all the
    evidence (design §5.1). Logs exactly one row via
    :func:`log_attribution_verdict` before returning. Never writes a contact
    record and never parks a suspect file — that is the WRITER's job (design
    §4.1), via :func:`park_suspect`, once it has decided how to act on the
    verdict for its own mode.
    """
    key = value_key_for(context, value)
    checks: list[CheckEvidence] = []
    candidates: list[str] = []

    d1 = _check_d1(
        value,
        target_uid=target_uid,
        target_name=target_name,
        target_type=target_type,
        context=context,
    )
    disposition = DISPOSITION_PASS
    if d1 is not None:
        checks.append(d1)
        if d1.check_id in (CHECK_D1_NARROW, CHECK_D1_DOMAIN):
            disposition = DISPOSITION_NON_PERSONAL
            verdict = AttributionVerdict(
                disposition=disposition,
                checks=tuple(checks),
                candidates=(),
                value_key=key,
            )
            log_attribution_verdict(context, verdict, target_uid=target_uid, writer=writer)
            return verdict
        disposition = DISPOSITION_SUSPECT  # D1-role

    holders = tuple(u for u in _holder_uids(context, value) if u != target_uid)

    live_holders = tuple(u for u in holders if _has_live_page(context, u))
    if live_holders:
        checks.append(CheckEvidence(check_id=CHECK_D2_HELD_ELSEWHERE, uids=live_holders))
        disposition = DISPOSITION_SUSPECT
        for u in live_holders:
            if u not in candidates:
                candidates.append(u)

    if target_type is not None and target_type != "person":
        checks.append(CheckEvidence(check_id=CHECK_D3_NOT_A_PERSON, label=target_type))
        disposition = DISPOSITION_SUSPECT
    elif target_name and context.entity_index is not None:
        entry = context.entity_index.lookup(target_name)
        if entry is not None and entry.type == "company":
            checks.append(CheckEvidence(check_id=CHECK_D3_NOT_A_PERSON, label="company"))
            disposition = DISPOSITION_SUSPECT

    if len(holders) >= 2:
        checks.append(CheckEvidence(check_id=CHECK_D4_FAN_OUT, uids=holders))
        disposition = DISPOSITION_SUSPECT
        for u in holders:
            if u not in candidates:
                candidates.append(u)

    # Child C (athenaeum#2215): run after every D-check, on every value that
    # reaches here — a suspect disposition from D1-role/D2-D4 does not stop
    # the run, so the evidence stays complete (design §5.1).
    c1 = _check_c1(key, target_uid=target_uid, context=context)
    if c1 is not None:
        checks.append(c1)
        disposition = DISPOSITION_SUSPECT
        for u in c1.uids:
            if u not in candidates:
                candidates.append(u)

    c2 = _check_c2(value, target_uid=target_uid, context=context)
    if c2 is not None:
        checks.append(c2)
        disposition = DISPOSITION_SUSPECT
        for u in c2.uids:
            if u not in candidates:
                candidates.append(u)

    c3 = _check_c3(value, target_uid=target_uid, source_ref=source_ref, context=context)
    if c3 is not None:
        checks.append(c3)
        disposition = DISPOSITION_SUSPECT
        for u in c3.uids:
            if u not in candidates:
                candidates.append(u)

    verdict = AttributionVerdict(
        disposition=disposition,
        checks=tuple(checks),
        candidates=tuple(candidates),
        value_key=key,
    )
    log_attribution_verdict(context, verdict, target_uid=target_uid, writer=writer)
    return verdict


# ---------------------------------------------------------------------------
# Prose-compile scrub (athenaeum#2216)
# ---------------------------------------------------------------------------


def scrub_compiled_contact_tokens(
    body: str,
    *,
    subject_uid: str,
    source_ref: str | dict[str, Any] | None,
    context: AttributionContext,
    target_name: str | None = None,
    target_type: str | None = None,
    spans: Sequence[tuple[int, int, str]] | None = None,
) -> tuple[str, list[str]]:
    """Remove every contact token from tier-3 compiled output (design §10.2).

    *spans* are the tokens to remove, as ``(start, end, field)`` in *body*, when the caller
    has looked at the text already (athenaeum#3999): exactly those places are cut, and any
    other token is one that a recorded decision lets stay. ``None`` looks for them here.

    Child G of epic athenaeum#2192. A compile can write an address or phone number from a
    note into a page body. The compile used to take each out with this function; it now
    decides about flagged values instead (athenaeum#4003), and only
    ``athenaeum privacy scrub`` calls this, on pages that are already there. Returns
    ``(scrubbed_body, removed_tokens)``; a body with no email/phone-shaped token comes back
    byte-identical (same string), and ``removed_tokens`` is empty.

    Finds tokens with the existing detectors
    (:func:`athenaeum.contact_patterns.find_inline_emails` /
    :func:`athenaeum.pii.find_inline_phones`) and removes every occurrence of
    each one, replacing it with nothing (design §10.2's first option — a
    neutral marker is the design's other sanctioned option, not needed here
    since nothing downstream re-parses the body for sentence structure).

    **The athenaeum#1461 name-field carve-out.** A token that IS *target_name*'s
    own email/phone-shaped value (the athenaeum#502 "name is a raw contact
    address" population) is a durable identifier, most visibly echoed back
    verbatim in a page's own heading — exactly the token
    :func:`athenaeum.storage_migrate.plan_pii_migration` preserves rather
    than redacts. Reused here via
    :func:`athenaeum.pii.name_field_pii_values` rather than re-derived, so
    the two call sites can never drift apart on what counts as the carve-out.

    **Nothing is lost.** Every removed token (the carve-out above means a
    name-field token is never a removal candidate in the first place) is
    sent through :func:`check_contact_attribution` with
    ``writer="prose-compile"``, *source_ref* as the source and *subject_uid*
    as the target, regardless of the verdict's disposition (unlike the other
    four writers, which only park a non-``pass`` verdict, this writer has no
    "file it on the record" path at all in observe mode, so a ``pass`` token
    would otherwise vanish with no trace).

    **Issue athenaeum#2220 adds the enforce path design §10.2 describes, with
    one all-or-nothing gate** (:data:`QUESTION_CLASSES` all in
    :attr:`AttributionContext.enforced_classes`, i.e. every class enforced —
    unconditional under a literal ``enforce``, and reachable under ``auto``
    only once every class has independently cleared calibration+ack): a
    ``pass`` token has no question class of its own for a PARTIAL ``auto``
    to gate against, so this writer only ever leaves observe behaviour for
    the fully-measured case, never a half-enforced one.

    - **Not fully enforced** (``observe``, or ``auto`` with any class still
      unmeasured): unchanged from before this issue. Every token — any
      disposition — is parked via :func:`park_suspect` as a **shadow**
      suspect (design §10.2: "In observe mode, every token is parked as a
      shadow entry"), and nothing is ever filed on a record.
    - **Fully enforced:** a ``pass`` token is instead FILED on the
      subject's own record via :func:`athenaeum.pii.record_contact_value`
      with :data:`athenaeum.pii.USAGE_CLASS_UNCLASSIFIED` — never
      ``observed``, because this writer only ever confirmed the
      deterministic checks found no reason to suspect the token, not that
      the note actually named it as the subject's own. A non-``pass``
      verdict is parked via :func:`park_suspect`, with its candidates, so
      re-attribution can later file it on its real owner —
      :func:`should_enforce_verdict` decides the shadow flag exactly as it
      does for the other four writers (D1-narrow non-shadow in every mode;
      D1-domain shadow in every mode, design §17 decision 3; any other
      suspect non-shadow because every class is enforced here by
      construction).
    """
    if spans is None:
        tagged_tokens = [(t, "emails") for t in contact_patterns.find_inline_emails(body)]
        tagged_tokens += [(t, "phones") for t in pii.find_inline_phones(body)]
    else:
        tagged_tokens = list(
            dict.fromkeys(
                (body[start:end], name)
                for name in ("emails", "phones")
                for start, end, field_name in sorted(spans)
                if field_name == name
            )
        )
    if not tagged_tokens:
        return body, []

    name_pii_values = (
        set(pii.name_field_pii_values({"name": target_name})) if target_name else set()
    )
    # Issue athenaeum#2220: see the docstring's "all-or-nothing gate" above.
    full_enforce = context.enforced_classes == frozenset(QUESTION_CLASSES)

    removed: list[str] = []
    dropped: list[str] = []
    for token, record_field in tagged_tokens:
        if token in name_pii_values:
            continue
        # athenaeum#3168: a field a `to: []` rule discards is stored nowhere, so
        # nothing is attributed, filed, logged or parked for it (each of those
        # carries a key derived from the value). The token is still removed
        # from the compiled body, as for every other token.
        try:
            nowhere = storage.discard_setting(
                default_rule(), record_field, target_type, context.config
            )
        except StorageConfigError:
            nowhere = None
        if nowhere is not None:
            note_discard(nowhere)
            dropped.append(token)
            continue
        if not context.writer.may_read():
            # Set aside for the owner.
            unasked = AttributionVerdict(DISPOSITION_PASS, (), (), value_key_for(context, token))
            park_suspect(
                context,
                token,
                unasked,
                target_uid=subject_uid,
                target_name=target_name,
                writer=WRITER_PROSE_COMPILE,
                source_ref=source_ref,
                shadow=True,
            )
            removed.append(token)
            continue
        verdict = check_contact_attribution(
            token,
            target_uid=subject_uid,
            target_name=target_name,
            target_type=target_type,
            source_ref=source_ref,
            writer=WRITER_PROSE_COMPILE,
            context=context,
        )
        filed = False
        if full_enforce and verdict.disposition == DISPOSITION_PASS:
            written = pii.record_contact_value(
                context.contacts_place,
                token,
                uid=subject_uid,
                name=target_name,
                usage_class=pii.USAGE_CLASS_UNCLASSIFIED,
                field=record_field,
                source=source_ref if source_ref is not None else "",
                observed_at=now_iso(),
                # athenaeum#4191: a later lookup in this run must see it. The
                # index covers one surface; another place is scanned instead.
                index=(
                    context.excluded_index
                    if context.excluded_index.contacts_root
                    == getattr(context.contacts_place, "root", context.contacts_place)
                    else None
                ),
            )
            filed = written.path is not None
        if not filed:
            # A write the surface declined is parked too, so the token is not lost.
            # Not fully enforced: unconditional shadow=True, byte-identical
            # to this writer's pre-athenaeum#2220 behaviour (the design's
            # "every token is parked as a shadow entry" in observe mode).
            # Fully enforced: the shared per-verdict decision every other
            # writer already uses.
            shadow = True if not full_enforce else not should_enforce_verdict(verdict, context)
            park_suspect(
                context,
                token,
                verdict,
                target_uid=subject_uid,
                target_name=target_name,
                writer=WRITER_PROSE_COMPILE,
                source_ref=source_ref,
                shadow=shadow,
            )
        removed.append(token)

    gone = {*removed, *dropped}
    if spans is not None:
        cut = [range(a, b) for a, b, _ in spans if body[a:b] in gone]
        out = {i for places in cut for i in places}
        return "".join(c for i, c in enumerate(body) if i not in out), removed
    scrubbed = body
    for token, _ in tagged_tokens:
        if token in gone:
            scrubbed = scrubbed.replace(token, "")
    return scrubbed, removed


# ---------------------------------------------------------------------------
# Excluded-surface storage: the attribution log and the suspect park file
# ---------------------------------------------------------------------------


def default_attribution_log_path(contacts_root: Path) -> Path:
    """Default attribution ledger path: ``<contacts_root>/_attribution_log.jsonl``."""
    return Path(contacts_root) / ATTRIBUTION_LOG_FILENAME


def _where_root(context: AttributionContext, where: "storage.Destination | Path | None") -> Path:
    """The directory an attribution write goes under.

    *where* is a path the caller holds or a destination the store issued; with neither
    the write follows the context, whose place the store issued when it was built.
    """
    if where is None:
        return context.private_root
    if isinstance(where, storage.Destination):
        if not storage.is_issued(where):
            raise TypeError("a Destination must be issued by the store (athenaeum.storage.place)")
        return where.root
    return Path(where)


def log_attribution_verdict(
    context: AttributionContext,
    verdict: AttributionVerdict,
    *,
    target_uid: str,
    writer: str,
    mode: str = "observe",
    where: "storage.Destination | Path | None" = None,
) -> None:
    """Append one row to the attribution log. Carries no value (design §4.3).

    One row per verdict: ``value_key``, uids, writer, disposition, check ids
    and mode — never the value itself, so the log is safe to read without
    the per-deployment key.
    """
    row = {
        "v": ATTRIBUTION_LOG_VERSION,
        "value_key": verdict.value_key,
        "target_uid": target_uid,
        "writer": writer,
        "disposition": verdict.disposition,
        "checks": [c.check_id for c in verdict.checks],
        "candidates": list(verdict.candidates),
        "mode": mode,
        "at": now_iso(),
    }
    _append_row(default_attribution_log_path(_where_root(context, where)), row)


def _suspect_path(
    context: AttributionContext,
    verdict: AttributionVerdict,
    target_uid: str,
    where: "storage.Destination | Path | None" = None,
) -> Path:
    return (
        _where_root(context, where)
        / ATTRIBUTION_SUSPECTS_DIRNAME
        / f"{verdict.value_key}-{target_uid}.md"
    )


def _records(context: AttributionContext) -> suspect_records.Records:
    return suspect_records.Records(
        context.store,
        context.config,
        storage.open_value_key(lambda: context.value_key_secret),
        context.contacts_destination,
        index=context.excluded_index,
    )


def park_suspect(
    context: AttributionContext,
    value: str,
    verdict: AttributionVerdict,
    *,
    target_uid: str,
    target_name: str | None,
    writer: str,
    source_ref: str | dict[str, Any] | None,
    shadow: bool,
    where: "storage.Destination | Path | None" = None,
    cards: storage.Cards | None = None,
    leaving: Path | None = None,
) -> Path:
    """Park *value* for *target_uid* on the excluded surface (design §4.3).

    *where* is a path the caller holds or a destination the store issued; by
    default the file goes under the context's :attr:`~AttributionContext.private_root`.

    One file per (value, target) pair, at ``<private_root>/_attribution/
    suspects/<value_key>-<target_uid>.md``. Idempotent: re-parking the SAME
    (value, target) merges into the existing file rather than duplicating it
    — checks and candidates union (first-seen order), ``shadow`` only ever
    ratchets from ``True`` to ``False`` (once a value has been parked
    non-shadow — i.e. actually enforced, D1-narrow — a later observe-mode
    re-park must never make it look merely observed again). A re-park whose
    merged result is byte-identical to what is already on disk writes
    nothing.

    The file names the private record of the value and does not hold it
    (:mod:`athenaeum.suspect_records`, athenaeum#4517). *cards* are those of a caller
    about to put the value away for a page, so that both name one record. Only when no
    record can be written now does the file hold the value, until a later run. *leaving* is
    a contact record that has the value and is about to go.
    """
    path = _suspect_path(context, verdict, target_uid, where)
    records, read = _records(context), suspect_value_reader(context)

    def record_of(existing: dict[str, Any]) -> str | None:
        """The record the file names already, while it leads to the value; else the one there is
        or a new one."""
        named = existing.get(suspect_records.RECORD_FIELD)
        if named and leaving is None and read(existing) == value:
            return str(named)
        return records.pointer_for(value, target_uid, cards, leaving)

    def plan(existing_text: str | None) -> str | None:
        existing_meta: dict[str, Any] = {}
        if existing_text is not None:
            existing_meta, _ = parse_frontmatter(existing_text)
            if not isinstance(existing_meta, dict):
                existing_meta = {}

        existing_checks = [str(c) for c in (existing_meta.get("checks") or [])]
        new_checks = [c.check_id for c in verdict.checks]
        merged_checks = existing_checks + [c for c in new_checks if c not in existing_checks]

        existing_candidates = [str(c) for c in (existing_meta.get("candidates") or [])]
        merged_candidates = existing_candidates + [
            c for c in verdict.candidates if c not in existing_candidates
        ]

        existing_shadow = bool(existing_meta.get("shadow", True))
        merged_shadow = existing_shadow and shadow

        record = record_of(existing_meta)
        meta: dict[str, object] = {
            **({"value": value} if record is None else {suspect_records.RECORD_FIELD: record}),
            "value_key": verdict.value_key,
            "target_uid": target_uid,
            "target_name": target_name,
            "writer": writer,
            "source": source_ref,
            "disposition": verdict.disposition,
            "checks": merged_checks,
            "candidates": merged_candidates,
            "shadow": merged_shadow,
            "updated_at": now_iso(),
        }
        # Issue athenaeum#2212: keys a LATER actor stamped on this file and this
        # function does not author. Carried forward verbatim, appended after
        # everything above so the pre-athenaeum#2212 key order is untouched.
        # Without this, a routine observe-mode re-park would rebuild `meta` from
        # its own inputs and silently drop the recorded judgement
        # (:func:`record_suspect_judgement`). The idempotency property below is
        # unaffected: an unchanged re-park still produces identical merged bytes.
        for carried in _SUSPECT_CARRIED_FORWARD_KEYS:
            if carried in existing_meta:
                meta[carried] = existing_meta[carried]
        body = (
            "Attribution suspect entry (issue athenaeum#2210). This record is outside "
            "the corpus: not embedded, recalled, or merge-eligible. Reversible with "
            "`athenaeum attribution place` (design §9.4).\n"
        )
        if existing_text is not None:
            # Compare on everything except updated_at, so an unchanged re-park
            # (the idempotency property) writes nothing at all.
            existing_compare = dict(existing_meta)
            existing_compare.pop("updated_at", None)
            new_compare = dict(meta)
            new_compare.pop("updated_at", None)
            if existing_compare == new_compare:
                return None
        return render_frontmatter(meta) + "\n" + body

    _read_modify_write(path, plan)
    return path


__all__ = [
    "WRITER_OBSERVED_CONTACT",
    "WRITER_CORRECTION_ADD",
    "WRITER_PII_MIGRATION",
    "WRITER_CONTACT_FOLD",
    "WRITER_PROSE_COMPILE",
    "WRITER_RE_ATTRIBUTION",
    "WRITER_IDS",
    "DISPOSITION_PASS",
    "DISPOSITION_NON_PERSONAL",
    "DISPOSITION_SUSPECT",
    "CHECK_D1_NARROW",
    "CHECK_D1_DOMAIN",
    "CHECK_D1_ROLE",
    "CHECK_D2_HELD_ELSEWHERE",
    "CHECK_D3_NOT_A_PERSON",
    "CHECK_D4_FAN_OUT",
    "CHECK_C1_INLINE_ELSEWHERE",
    "CHECK_C2_LOCAL_PART_NAMES_OTHER",
    "CHECK_C3_SOURCE_CONTEXT",
    "BUILTIN_RELAY_LOCAL_PREFIXES",
    "ROLE_LOCAL_PARTS",
    "BUILTIN_CONTEXT_LABELS",
    "QUOTED_BLOCK_LABEL",
    "ATTRIBUTION_LOG_VERSION",
    "ATTRIBUTION_LOG_FILENAME",
    "CheckEvidence",
    "AttributionVerdict",
    "AttributionContext",
    "is_d1_narrow",
    "should_enforce_verdict",
    "build_attribution_context",
    "value_context",
    "check_contact_attribution",
    "scrub_compiled_contact_tokens",
    "default_attribution_log_path",
    "log_attribution_verdict",
    "park_suspect",
    "value_key_for",
]


# ---------------------------------------------------------------------------
# Escalation: the judge function and the calibration record (athenaeum#2211)
# ---------------------------------------------------------------------------
#
# Child D of epic athenaeum#2192, designed in
# ``docs/design/attribution-verification.md`` §6 ("Escalation contract") and
# §12 ("The calibration eval"). Appended at the very end of the module
# (after :func:`park_suspect` and the module's original ``__all__``) rather
# than interleaved with the checks above: two sibling lanes (issues
# athenaeum#2215, athenaeum#2216) edit this same file concurrently, in the
# regions between :func:`_check_d1` and :func:`check_contact_attribution`,
# and between :func:`check_contact_attribution` and
# :func:`default_attribution_log_path`, respectively. This section never
# touches either region, and the module's new public names are exported via
# a SECOND ``__all__ +=`` below rather than editing the original list.
#
# **EntityBrief** (design §6.2) is not defined anywhere else in the tree:
# issue athenaeum#2210 (child B) only carries bare uid strings in
# :class:`AttributionVerdict.candidates`, and the design cites
# ``EntityBrief`` only in §6.2's ``AttributionQuestion`` shape, with no
# separate section defining its fields beyond the inline comment ("uid,
# name, type, aliases, employer/domain hints"). Issue athenaeum#2215's own
# C1-C3 checks are the other plausible owner (its candidates feed
# ``AttributionQuestion.candidates``), but neither this issue's brief nor
# the design assigns it there explicitly, so it is defined HERE, next to
# its only other consumer in this codebase today. If athenaeum#2215 also
# defines an ``EntityBrief``, the two definitions need reconciling at merge
# time — flagged in this lane's report to the orchestrator.


@dataclass(frozen=True)
class EntityBrief:
    """A lightweight entity reference carried on an escalation question.

    Design §6.2's field list for ``AttributionQuestion.target`` /
    ``.holders`` / ``.candidates``: "uid, name, type, aliases, employer/
    domain hints". Deliberately minimal — just enough identity for the judge
    prompt to reason about ownership, never a full :class:`EntityIndex`
    lookup result.
    """

    uid: str
    name: str
    type: str | None = None
    aliases: tuple[str, ...] = ()
    employer_domain_hints: tuple[str, ...] = ()


@dataclass(frozen=True)
class AttributionQuestion:
    """The escalation's input for one (value, target) pair (design §6.2).

    Built by a caller from a :class:`AttributionVerdict`'s evidence once the
    seam (:func:`check_contact_attribution`) has returned ``suspect`` — the
    escalation itself only ever runs on a ``suspect`` verdict (design §6.1).
    """

    value: str
    target: EntityBrief
    holders: tuple[EntityBrief, ...] = ()
    candidates: tuple[EntityBrief, ...] = ()
    checks: tuple[CheckEvidence, ...] = ()
    source_excerpt: str | None = None


#: Verdict vocabulary (design §6.3). ``unclear`` is the fail-closed verdict:
#: no client, an API error, unparseable output, or an out-of-vocabulary
#: verdict from the model all yield this with ``score=0``.
JUDGEMENT_OWN = "own"
JUDGEMENT_OTHER_KNOWN = "other-known"
JUDGEMENT_OTHER_UNKNOWN = "other-unknown"
JUDGEMENT_ALIAS = "alias"
JUDGEMENT_SAME_ENTITY = "same-entity"
JUDGEMENT_NON_PERSONAL = "non-personal"
JUDGEMENT_UNCLEAR = "unclear"

JUDGEMENT_VERDICTS: tuple[str, ...] = (
    JUDGEMENT_OWN,
    JUDGEMENT_OTHER_KNOWN,
    JUDGEMENT_OTHER_UNKNOWN,
    JUDGEMENT_ALIAS,
    JUDGEMENT_SAME_ENTITY,
    JUDGEMENT_NON_PERSONAL,
    JUDGEMENT_UNCLEAR,
)

#: ``alias_relation`` vocabulary for a :data:`JUDGEMENT_ALIAS` verdict
#: (design §6.3).
ALIAS_RELATION_ROLE_INBOX = "role-inbox"
ALIAS_RELATION_SHARED = "shared"
ALIAS_RELATION_FORMER_NAME = "former-name"
ALIAS_RELATION_PERSONAL_ALIAS = "personal-alias"

ALIAS_RELATIONS: tuple[str, ...] = (
    ALIAS_RELATION_ROLE_INBOX,
    ALIAS_RELATION_SHARED,
    ALIAS_RELATION_FORMER_NAME,
    ALIAS_RELATION_PERSONAL_ALIAS,
)


@dataclass(frozen=True)
class AttributionJudgement:
    """The escalation's answer for one :class:`AttributionQuestion` (design §6.3).

    ``owner_uid`` is set for :data:`JUDGEMENT_OTHER_KNOWN` and
    :data:`JUDGEMENT_SAME_ENTITY`. ``alias_relation`` is set for
    :data:`JUDGEMENT_ALIAS`. ``score`` is the raw confidence signal (design
    §6.5) — ``0.0`` on every fail-closed path. ``model``/``prompt_sha256``
    are always populated, even on a fail-closed answer, so a caller can log
    which model/prompt an ``unclear`` verdict came from.
    """

    verdict: str
    owner_uid: str | None = None
    alias_relation: str | None = None
    quote: str | None = None
    score: float = 0.0
    model: str = ""
    prompt_sha256: str = ""


# ---------------------------------------------------------------------------
# Question classes (design §6.6)
# ---------------------------------------------------------------------------

QUESTION_CLASS_HELD_ELSEWHERE = "held-elsewhere"
QUESTION_CLASS_NAMES_OTHER = "names-other"
QUESTION_CLASS_SOURCE_CONTEXT = "source-context"
QUESTION_CLASS_NON_PERSON_TARGET = "non-person-target"
QUESTION_CLASS_ROLE_UNMATCHED = "role-unmatched"

QUESTION_CLASSES: tuple[str, ...] = (
    QUESTION_CLASS_HELD_ELSEWHERE,
    QUESTION_CLASS_NAMES_OTHER,
    QUESTION_CLASS_SOURCE_CONTEXT,
    QUESTION_CLASS_NON_PERSON_TARGET,
    QUESTION_CLASS_ROLE_UNMATCHED,
)

#: Design §6.6's table, in order (strongest ownership evidence first — the
#: order IS the tie-break when several classes' checks fired). The C1-C3
#: check-id strings are issue athenaeum#2215's (that issue's own C1-C3
#: checks, landing in this same module's ``_check_d1``-to-
#: ``check_contact_attribution`` region) — referenced here as the literal
#: strings design §5's naming convention predicts ("C1", "C2", "C3"), not as
#: imported constants, because athenaeum#2215 may not have landed yet in
#: this checkout. This function needs no edit once it does, only the check
#: ids a :class:`CheckEvidence` actually carries need to match.
_QUESTION_CLASS_TRIGGERS: tuple[tuple[str, frozenset[str]], ...] = (
    (QUESTION_CLASS_HELD_ELSEWHERE, frozenset({CHECK_D2_HELD_ELSEWHERE, CHECK_D4_FAN_OUT, "C1"})),
    (QUESTION_CLASS_NAMES_OTHER, frozenset({"C2"})),
    (QUESTION_CLASS_SOURCE_CONTEXT, frozenset({"C3"})),
    (QUESTION_CLASS_NON_PERSON_TARGET, frozenset({CHECK_D3_NOT_A_PERSON})),
    (QUESTION_CLASS_ROLE_UNMATCHED, frozenset({CHECK_D1_ROLE})),
)


def question_class_for(checks: tuple[CheckEvidence, ...]) -> str:
    """The question class *checks* belongs to (design §6.6).

    Table order is the tie-break: when several classes' checks fired, the
    first one in :data:`_QUESTION_CLASS_TRIGGERS`'s order wins. Falls back
    to :data:`QUESTION_CLASS_ROLE_UNMATCHED` — the weakest-evidence class —
    when nothing in the table matches, rather than raising, so a judge call
    always resolves to some class.
    """
    fired = {c.check_id for c in checks}
    for question_class, trigger_ids in _QUESTION_CLASS_TRIGGERS:
        if fired & trigger_ids:
            return question_class
    return QUESTION_CLASS_ROLE_UNMATCHED


# ---------------------------------------------------------------------------
# The calibration record (design §12.4)
# ---------------------------------------------------------------------------

#: Signal vocabulary (design §6.5).
SIGNAL_SELF_REPORTED = "self-reported"
SIGNAL_AGREEMENT_K3 = "agreement-k3"
SIGNAL_CLASS_LEVEL = "class-level"

SIGNALS: tuple[str, ...] = (SIGNAL_SELF_REPORTED, SIGNAL_AGREEMENT_K3, SIGNAL_CLASS_LEVEL)

#: Packaged location of the shipped calibration record (design §12.4):
#: ``local.resource``-loaded, like
#: :func:`athenaeum.erasure.available_retention_packs`'s packaged packs —
#: never a bare :class:`~pathlib.Path` literal, so the loader works
#: identically from an editable install and from the built wheel.
CALIBRATION_RECORD_PACKAGE = "athenaeum.calibration_data"
CALIBRATION_RECORD_FILENAME = "contact_attribution.yaml"

_CALIBRATION_ENTRY_REQUIRED_FIELDS: tuple[str, ...] = (
    "question_class",
    "model",
    "prompt_sha256",
    "signal",
    "bins",
    "threshold",
    "n_fit",
    "n_holdout",
    "holdout_accuracy_above",
    "holdout_wilson_lb",
    "abstain_share",
    "dataset_sha256",
    "measured_at",
    "passes",
)


class CalibrationRecordError(ValueError):
    """The shipped calibration record failed schema validation.

    Raised at LOAD time, never half-swallowed: a corrupt record must fail
    loudly rather than silently degrade a tier decision (design §12.4).
    """


@dataclass(frozen=True)
class CalibrationEntry:
    """One question class's calibration row (design §12.4's YAML shape).

    ``ece``/``auroc`` are ``None`` for a :data:`SIGNAL_CLASS_LEVEL` entry —
    design §12.3: "Signal 3 has no ECE", and by the same reasoning no AUROC
    either, since there is no scalar score to rank.

    ``measured`` (issue athenaeum#2342, optional field — absent in every
    record shipped before this issue) is ``False`` only for a class the
    calibration sweep never ran at all; a measured failure still carries
    its real numbers with ``passes: false``. Defaults to ``True`` when the
    row omits the field, so an older shipped record (every row genuinely
    measured, just never passing) keeps reading exactly as it always did.
    """

    question_class: str
    model: str
    prompt_sha256: str
    signal: str
    bins: tuple[tuple[float, float, float], ...]
    threshold: float
    n_fit: int
    n_holdout: int
    holdout_accuracy_above: float
    holdout_wilson_lb: float
    abstain_share: float
    dataset_sha256: str
    measured_at: str
    passes: bool
    ece: float | None = None
    auroc: float | None = None
    measured: bool = True


def _calibration_entry_from_dict(raw: dict[str, Any]) -> CalibrationEntry:
    missing = [f for f in _CALIBRATION_ENTRY_REQUIRED_FIELDS if f not in raw]
    if missing:
        raise CalibrationRecordError(
            f"calibration entry missing required field(s): {missing}"
        )
    question_class = str(raw["question_class"])
    if question_class not in QUESTION_CLASSES:
        raise CalibrationRecordError(f"unknown question_class {question_class!r}")
    signal = str(raw["signal"])
    if signal not in SIGNALS:
        raise CalibrationRecordError(
            f"unknown signal {signal!r} for class {question_class!r}"
        )
    bins_raw = raw.get("bins") or []
    try:
        bins = tuple((float(b[0]), float(b[1]), float(b[2])) for b in bins_raw)
    except (TypeError, ValueError, IndexError) as exc:
        raise CalibrationRecordError(
            f"malformed bins for class {question_class!r}: {bins_raw!r}"
        ) from exc
    try:
        return CalibrationEntry(
            question_class=question_class,
            model=str(raw["model"]),
            prompt_sha256=str(raw["prompt_sha256"]),
            signal=signal,
            bins=bins,
            threshold=float(raw["threshold"]),
            n_fit=int(raw["n_fit"]),
            n_holdout=int(raw["n_holdout"]),
            holdout_accuracy_above=float(raw["holdout_accuracy_above"]),
            holdout_wilson_lb=float(raw["holdout_wilson_lb"]),
            ece=float(raw["ece"]) if raw.get("ece") is not None else None,
            auroc=float(raw["auroc"]) if raw.get("auroc") is not None else None,
            abstain_share=float(raw["abstain_share"]),
            dataset_sha256=str(raw["dataset_sha256"]),
            measured_at=str(raw["measured_at"]),
            passes=bool(raw["passes"]),
            measured=bool(raw.get("measured", True)),
        )
    except (TypeError, ValueError) as exc:
        raise CalibrationRecordError(
            f"malformed calibration entry for class {question_class!r}: {exc}"
        ) from exc


def load_calibration_record() -> dict[str, CalibrationEntry]:
    """Load the shipped contact-attribution calibration record, by class.

    Raises :class:`CalibrationRecordError` on any schema violation
    (duplicate class, unknown class/signal, missing/malformed field) —
    never returns a partial record.
    """
    raw_text = local.resource(CALIBRATION_RECORD_PACKAGE, CALIBRATION_RECORD_FILENAME).decode(
        "utf-8"
    )
    loaded = yaml.safe_load(raw_text) or []
    if not isinstance(loaded, list):
        raise CalibrationRecordError(
            f"{CALIBRATION_RECORD_FILENAME} must parse to a list of entries, "
            f"got {type(loaded).__name__}"
        )
    by_class: dict[str, CalibrationEntry] = {}
    for row in loaded:
        if not isinstance(row, dict):
            raise CalibrationRecordError(f"calibration entry is not a mapping: {row!r}")
        entry = _calibration_entry_from_dict(row)
        if entry.question_class in by_class:
            raise CalibrationRecordError(
                f"duplicate calibration entry for class {entry.question_class!r}"
            )
        by_class[entry.question_class] = entry
    return by_class


def recommended_model_for_class(question_class: str) -> str | None:
    """The calibration record's recommended model for *question_class*.

    ``None`` when the record cannot be loaded, carries no entry for this
    class, or that entry does not :attr:`~CalibrationEntry.passes` — design
    §12.4: "If no tier passes, the class has no recommended tier." Never
    raises: a corrupt or missing shipped record degrades to "no
    recommendation", which is exactly today's shipped state (every entry
    ships ``passes: false`` until a live eval run records real numbers).
    """
    try:
        record = load_calibration_record()
    except (CalibrationRecordError, OSError, FileNotFoundError):
        return None
    entry = record.get(question_class)
    if entry is None or not entry.passes:
        return None
    return entry.model


# ---------------------------------------------------------------------------
# Model resolution (design §6.4)
# ---------------------------------------------------------------------------


def _get_attribution_model(
    question_class: str,
    config: dict[str, Any] | None,
    *,
    calibration_model: str | None = None,
) -> str:
    """Resolve the judge model for *question_class* (design §6.4).

    Precedence: env ``ATHENAEUM_ATTRIBUTION_MODEL`` > yaml
    ``models.attribution_<question_class>`` > yaml ``models.attribution`` >
    *calibration_model* (:func:`recommended_model_for_class`'s result for
    this class) > :data:`athenaeum.spend_settings.DEFAULT_CLASSIFY_MODEL`. No path
    here ever escalates to a MORE expensive model on its own initiative —
    if the class's measured tier is not confident enough, the item goes to
    a human (design §8), never to a bigger model.
    """
    env = os.environ.get("ATHENAEUM_ATTRIBUTION_MODEL")
    if env:
        return env
    if isinstance(config, dict):
        models_cfg = config.get("models")
        if isinstance(models_cfg, dict):
            raw = models_cfg.get(f"attribution_{question_class}")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
            raw = models_cfg.get("attribution")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    if calibration_model:
        return calibration_model
    return spend_settings.DEFAULT_CLASSIFY_MODEL


def _get_attribution_model_for_preflight(config: dict[str, Any] | None) -> str:
    """Single-string ``attribution`` knob resolution, for
    :func:`athenaeum.librarian._knob_model_getters`'s preflight (issue
    athenaeum#783/#1174: every ``prompt_registry.KNOBS`` member needs a
    ``Callable[[dict | None], str]`` getter there, to check the resolved
    model is priced before a real run starts).

    The judge itself resolves PER QUESTION CLASS via
    :func:`_get_attribution_model` (design §6.4) — preflight needs only one
    representative model per knob, so this calls that same resolver with
    an empty question class, which never matches a
    ``models.attribution_<class>`` override and falls straight through to
    the knob-wide ``models.attribution`` / default chain every question
    class shares before its own override.
    """
    return _get_attribution_model("", config)


# ---------------------------------------------------------------------------
# The prompt (design §6.4)
# ---------------------------------------------------------------------------


def _load_contact_attribution_judge_prompt() -> str:
    """Read the judge's system prompt from its packaged file (design §6.4).

    Loaded with :func:`athenaeum.storage.local.resource`, the same convention
    :func:`athenaeum.pii_hazard_classifier.load_pii_hazard_question` and
    :mod:`athenaeum.tiers`'s ``_load_name_resolution_confirm_prompt`` already
    established — prompt text is content, not code
    (``policies/prompt-text-is-content.md``).
    """
    return local.resource("athenaeum.prompts", "contact_attribution_judge.md").decode("utf-8")


#: Registered in ``prompt_registry.PROMPT_META`` (design §6.4) as a
#: module-level constant so ``prompt_registry._resolve`` can ``getattr`` it
#: — even though the TEXT lives in the packaged ``.md`` file above and is
#: loaded once at import time, never inlined as a literal here.
CONTACT_ATTRIBUTION_JUDGE_SYSTEM: str = _load_contact_attribution_judge_prompt()


def attribution_call_identity(
    question_class: str, config: dict[str, Any] | None = None
) -> tuple[str, str]:
    """The ``(model, prompt_sha256)`` pair a judge call for *question_class* uses.

    Both halves of the memo key (issue athenaeum#2212, design §4.3) that are
    resolvable BEFORE any call: the model
    (:func:`_get_attribution_model`, seeded with
    :func:`recommended_model_for_class`'s recommendation for this class) and
    the sha256 of the live judge prompt. Factored out of
    :func:`judge_contact_attribution` — which now calls it — rather than
    copied, so a memo LOOKUP (made before the call, which is the whole point
    of a memo) and the judgement a real call stamps cannot disagree about
    which model/prompt pair they are keyed on. Two copies of the same
    expression would silently miss on every lookup the moment one of them
    changed.
    """
    calibration_model = recommended_model_for_class(question_class)
    model = _get_attribution_model(
        question_class, config, calibration_model=calibration_model
    )
    prompt_sha256 = hashlib.sha256(
        CONTACT_ATTRIBUTION_JUDGE_SYSTEM.encode("utf-8")
    ).hexdigest()
    return model, prompt_sha256


#: Output budget: design §13 measures "about 250 output tokens" for one
#: escalation call. 512 gives 2x headroom over that measurement for the
#: quote + reasoning fields, resolved through the same
#: :func:`athenaeum.provider.resolve_max_tokens` seam every other stage uses
#: (so an operator can still override it).
_CONTACT_ATTRIBUTION_JUDGE_MAX_TOKENS = 512

#: Window around the cited value (design §6.2: "a window of at most a few
#: hundred tokens").
_SOURCE_EXCERPT_MAX_CHARS = 1200

#: Budget for the assembled <evidence> fence (athenaeum#2211, Seer finding
#: on PR athenaeum#2259): the value, every entity brief (target/holders/
#: candidates) and the fired-check labels, all together. Generous relative
#: to typical case sizes (a handful of short briefs plus a few check
#: lines) -- this is a safety cap against a pathological number of
#: holders/candidates, not a tuning knob.
_EVIDENCE_MAX_CHARS = 4000


def _format_entity_brief(brief: EntityBrief, *, label: str) -> str:
    lines = [f"{label}: {brief.name} (uid={brief.uid})"]
    if brief.type:
        lines.append(f"  type: {brief.type}")
    if brief.aliases:
        lines.append(f"  aliases: {', '.join(brief.aliases)}")
    if brief.employer_domain_hints:
        lines.append(
            f"  employer/domain hints: {', '.join(brief.employer_domain_hints)}"
        )
    return "\n".join(lines)


def _format_checks(checks: tuple[CheckEvidence, ...]) -> str:
    if not checks:
        return "  (none)"
    lines = []
    for check in checks:
        parts = [check.check_id]
        if check.label:
            parts.append(f"label={check.label}")
        if check.uids:
            parts.append(f"uids={','.join(check.uids)}")
        lines.append("  - " + " ".join(parts))
    return "\n".join(lines)


def _build_question_user_message(question: AttributionQuestion) -> str:
    """Render *question* into the judge call's user message.

    Every piece of attacker-influenced content is fenced with
    :func:`athenaeum.prompt_safety.fence_untrusted` — never interpolated
    bare (athenaeum#2211, Seer finding on PR athenaeum#2259). Two fenced
    regions, not one per field: a single ``<evidence>`` fence wraps the
    value, every :class:`EntityBrief` (``name``/``aliases``/
    ``employer_domain_hints`` all originate from ingested external
    content -- an email display name among them -- so they are
    attacker-influenced by construction, exactly like the value itself),
    and the fired checks' labels (:func:`_format_checks` -- a check label
    such as ``role-local-part:<local>`` embeds a substring of the value,
    so it carries the same risk). Wrapping each short field in its own
    fence would litter the prompt with delimiters and make a name harder
    to read as a name; one fence over the whole assembled region avoids
    that while still drawing the trust boundary around everything that
    did not originate from this module's own deterministic checks. A
    second, separate fence (unchanged from before this finding) wraps the
    source excerpt, which is a different piece of untrusted content (a
    free-text quote, not structured evidence) with its own existing tag.
    """
    evidence_lines = [
        f"Contact value under question: {question.value}",
        "",
        _format_entity_brief(question.target, label="Target"),
    ]
    if question.holders:
        evidence_lines.append("")
        evidence_lines.append("Other uids that already hold or name this value:")
        for holder in question.holders:
            evidence_lines.append(_format_entity_brief(holder, label="Holder"))
    if question.candidates:
        evidence_lines.append("")
        evidence_lines.append("Candidate owners the evidence points at:")
        for candidate in question.candidates:
            evidence_lines.append(_format_entity_brief(candidate, label="Candidate"))
    evidence_lines.append("")
    evidence_lines.append("Checks that fired:")
    evidence_lines.append(_format_checks(question.checks))

    sections = [
        fence_untrusted(
            "\n".join(evidence_lines), tag="evidence", max_chars=_EVIDENCE_MAX_CHARS
        ),
        "",
    ]
    if question.source_excerpt:
        sections.append(
            fence_untrusted(
                question.source_excerpt,
                tag="source_excerpt",
                max_chars=_SOURCE_EXCERPT_MAX_CHARS,
            )
        )
    else:
        sections.append("No source excerpt was available.")
    return "\n".join(sections)


# ---------------------------------------------------------------------------
# The judge (design §6.4)
# ---------------------------------------------------------------------------


def judge_contact_attribution(
    question: AttributionQuestion,
    client: "LLMBackend | None",
    config: dict[str, Any] | None = None,
    usage: TokenUsage | None = None,
) -> AttributionJudgement:
    """Ask the model to attribute *question*'s contact value (design §6.4).

    Follows the ``claim_kind.classify_claim_kind`` call pattern: the model
    comes from :func:`_get_attribution_model`, the call is wrapped in
    :func:`athenaeum._retry.with_retry`, and the output is strict JSON
    parsed with :func:`athenaeum.json_utils.extract_json_object`. Unlike
    that pattern, this one FAILS CLOSED (design §6.3): no client, an API
    error, unparseable output, or an out-of-vocabulary verdict all yield
    ``verdict="unclear"``/``score=0`` — never falls back to treating the
    value as settled. Never raises.
    """
    question_class = question_class_for(question.checks)
    # Issue athenaeum#2212: resolved through the SHARED
    # :func:`attribution_call_identity`, so the memo's pre-call lookup key
    # and this judgement's stamped (model, prompt_sha256) agree by
    # construction rather than by two copies of the same expression.
    model, prompt_sha256 = attribution_call_identity(question_class, config)

    def _unclear() -> AttributionJudgement:
        return AttributionJudgement(
            verdict=JUDGEMENT_UNCLEAR,
            score=0.0,
            model=model,
            prompt_sha256=prompt_sha256,
        )

    if client is None:
        return _unclear()

    user_msg = _build_question_user_message(question)
    try:
        response = with_retry(
            lambda: client.messages.create(
                model=model,
                max_tokens=resolve_max_tokens(
                    "attribution",
                    "ATHENAEUM_ATTRIBUTION_MAX_TOKENS",
                    _CONTACT_ATTRIBUTION_JUDGE_MAX_TOKENS,
                    config,
                ),
                thinking=cast(
                    "ThinkingConfigParam",
                    resolve_thinking(
                        "attribution",
                        "ATHENAEUM_ATTRIBUTION_THINKING",
                        "disabled",
                        config,
                    ),
                ),
                system=CONTACT_ATTRIBUTION_JUDGE_SYSTEM,
                messages=cast(
                    "list[MessageParam]", [{"role": "user", "content": user_msg}]
                ),
            ),
            description="contact_attribution_judge",
        )
    except Exception as exc:  # noqa: BLE001 -- fail closed, never raise (design §6.3)
        log.warning("pii_attribution: judge call failed (%s); unclear", exc)
        return _unclear()

    if usage is not None and hasattr(response, "usage"):
        input_toks, output_toks, cache_creation, cache_read = cache_usage_counts(
            response
        )
        usage.add(
            input_toks,
            output_toks,
            cache_creation,
            cache_read,
            model=model,
            knob="attribution",
        )

    try:
        raw_text = response_text(response)
    except (AttributeError, IndexError, ValueError):
        log.warning("pii_attribution: malformed judge response; unclear")
        return _unclear()

    payload = extract_json_object(raw_text)
    if not isinstance(payload, dict):
        log.warning("pii_attribution: no JSON object in judge response; unclear")
        return _unclear()

    verdict = payload.get("verdict")
    if not isinstance(verdict, str) or verdict not in JUDGEMENT_VERDICTS:
        log.warning(
            "pii_attribution: judge returned %r (not a valid verdict); unclear",
            verdict,
        )
        return _unclear()

    owner_uid_raw = payload.get("owner_uid")
    owner_uid = (
        str(owner_uid_raw)
        if isinstance(owner_uid_raw, str) and owner_uid_raw.strip()
        else None
    )

    alias_relation_raw = payload.get("alias_relation")
    alias_relation = (
        alias_relation_raw
        if isinstance(alias_relation_raw, str) and alias_relation_raw in ALIAS_RELATIONS
        else None
    )

    quote_raw = payload.get("quote")
    quote = str(quote_raw) if isinstance(quote_raw, str) and quote_raw.strip() else None

    try:
        score = float(payload.get("score", 0.0))
    except (TypeError, ValueError):
        score = 0.0
    score = min(1.0, max(0.0, score))

    return AttributionJudgement(
        verdict=verdict,
        owner_uid=owner_uid,
        alias_relation=alias_relation,
        quote=quote,
        score=score,
        model=model,
        prompt_sha256=prompt_sha256,
    )


__all__ += [
    "EntityBrief",
    "AttributionQuestion",
    "AttributionJudgement",
    "JUDGEMENT_OWN",
    "JUDGEMENT_OTHER_KNOWN",
    "JUDGEMENT_OTHER_UNKNOWN",
    "JUDGEMENT_ALIAS",
    "JUDGEMENT_SAME_ENTITY",
    "JUDGEMENT_NON_PERSONAL",
    "JUDGEMENT_UNCLEAR",
    "JUDGEMENT_VERDICTS",
    "ALIAS_RELATION_ROLE_INBOX",
    "ALIAS_RELATION_SHARED",
    "ALIAS_RELATION_FORMER_NAME",
    "ALIAS_RELATION_PERSONAL_ALIAS",
    "ALIAS_RELATIONS",
    "QUESTION_CLASS_HELD_ELSEWHERE",
    "QUESTION_CLASS_NAMES_OTHER",
    "QUESTION_CLASS_SOURCE_CONTEXT",
    "QUESTION_CLASS_NON_PERSON_TARGET",
    "QUESTION_CLASS_ROLE_UNMATCHED",
    "QUESTION_CLASSES",
    "question_class_for",
    "SIGNAL_SELF_REPORTED",
    "SIGNAL_AGREEMENT_K3",
    "SIGNAL_CLASS_LEVEL",
    "SIGNALS",
    "CALIBRATION_RECORD_PACKAGE",
    "CALIBRATION_RECORD_FILENAME",
    "CalibrationRecordError",
    "CalibrationEntry",
    "load_calibration_record",
    "recommended_model_for_class",
    "CONTACT_ATTRIBUTION_JUDGE_SYSTEM",
    "judge_contact_attribution",
]


# ---------------------------------------------------------------------------
# Escalation: calibrated thresholds, the verdict memo, and the placement
# entry point (athenaeum#2212)
# ---------------------------------------------------------------------------
#
# Child E of epic athenaeum#2192, designed in
# ``docs/design/attribution-verification.md`` §6 ("Escalation contract"),
# §7 ("Filing the result"), §8 ("The human queue and the threshold") and
# §9 ("Observe, then enforce"). Appended after athenaeum#2211's section for
# the same anchor-discipline reason that section gives: sibling lanes edit
# the regions above, and this one touches none of them. Its public names are
# exported via a THIRD ``__all__ +=`` below.
#
# **This issue is observe (shadow) mode only.** Nothing here files anything
# on its own initiative: :func:`escalate_contact_attribution_suspect` passes
# the caller's ``apply`` straight through to
# :func:`athenaeum.pii.place_contact_value`, and every pipeline caller in
# this issue passes ``apply=False``. Enforcement is athenaeum#2220.
#
# **Layering.** This module is L3 and must not reach L4
# (``tiers``/``pending_merges``/``librarian``/``batch``/``decisions``), in
# any form -- ``tests/test_import_graph_acyclic.py`` counts a
# function-local import as an edge. So:
#
# - the human-queue item is RETURNED as an :class:`athenaeum.models.
#   EscalationItem` (L1) for an L4 caller to hand to ``tiers.tier4_escalate``;
# - the same-entity merge proposal is RETURNED as an
#   :class:`AttributionMergeProposal` for an L4 caller to adapt onto
#   ``pending_merges.write_pending_merge``, and the proposer itself is
#   INJECTED by that caller;
# - the design §7.2 re-check is a callable this module binds to its own
#   :func:`check_contact_attribution`, which is how ``pii`` (an L3 sibling
#   this module imports) performs it without an import back.


# ---------------------------------------------------------------------------
# The calibrated mapping (design §6.5, §12.4)
# ---------------------------------------------------------------------------


def calibrated_probability(
    entry: CalibrationEntry,
    score: float,
    *,
    signal: str = SIGNAL_SELF_REPORTED,
) -> float:
    """Map a raw *score* through *entry*'s bins to a calibrated probability.

    Design §6.5: ``score`` is any scalar, and the calibration record maps it
    to an empirical probability of being correct. §12.4's ``bins`` are
    ``(lo, hi, observed_accuracy)`` triples in record order.

    **Edge semantics, stated rather than inferred** (the design gives the
    shape but not the boundary rule):

    - A bin matches when ``lo <= score < hi`` -- lower bound INCLUSIVE,
      upper bound EXCLUSIVE. §12.4's example bins share endpoints
      (``[0.0, 0.42, ...], [0.42, 0.70, ...]``), so this is the only reading
      under which they partition rather than overlap.
    - The LAST bin is closed at both ends (``lo <= score <= hi``). Without
      that, a score exactly at the top of the measured range -- ``1.0`` for
      a self-reported confidence -- would fall off the end of a record that
      demonstrably covers it.
    - A score BELOW the first bin's ``lo``, ABOVE the last bin's ``hi``, or
      in a GAP between two bins is **unmappable** and yields ``0.0``.
    - An EMPTY ``bins`` tuple means no mapping was ever measured, and also
      yields ``0.0``. This is today's shipped state for every class.

    **Fail safe.** Every unmappable case returns ``0.0`` -- a probability
    that cannot clear any threshold in ``[0, 1]`` except ``0.0`` itself, and
    :func:`threshold_for_class` returns ``None`` (not ``0.0``) for exactly
    the entries that have no measured bins, so such an item goes to a human
    (design §8.1). It never returns a default-HIGH probability: a wrongly
    placed address is not recoverable the way a false referral to a human is.

    **The score must be the kind the bins were measured on.** *signal* names
    what the caller's *score* IS (default :data:`SIGNAL_SELF_REPORTED`, the
    one thing the single-call escalation can supply). An entry whose own
    ``signal`` differs -- ``agreement-k3`` bins describe the share of three
    permuted calls that agreed, not one call's confidence -- is **not a map
    for that score** and yields ``0.0``, so the item goes to a human
    (design §6.5, §8.1). Without this gate a self-reported ``1.0`` read as
    "all three calls agreed" and cleared an agreement-calibrated threshold
    of ``1.0`` that no single call had earned (the Sentry finding on the
    athenaeum#2260 calibration record). No caller yet supplies an
    agreement score, so an ``agreement-k3`` class fails closed until one
    does.

    :data:`SIGNAL_CLASS_LEVEL` is handled explicitly, BEFORE any bin
    arithmetic. Design §6.5 signal 3: the score is a constant, so "the
    threshold degenerates to 'this class auto-files or it does not'". A
    passing class-level entry therefore returns ``1.0`` (the class
    auto-files; its own measured per-class accuracy is what cleared the bar,
    and *score* carries no information to weigh against it) and a
    non-passing one returns ``0.0``. Running such an entry through the bins
    would read its empty ``bins`` as an unmappable score and lose that
    distinction.
    """
    if entry.signal == SIGNAL_CLASS_LEVEL:
        return 1.0 if entry.passes else 0.0
    if signal != entry.signal:
        return 0.0
    if not entry.bins:
        return 0.0
    try:
        value = float(score)
    except (TypeError, ValueError):
        return 0.0
    last_index = len(entry.bins) - 1
    for position, (lo, hi, probability) in enumerate(entry.bins):
        if lo <= value < hi or (position == last_index and lo <= value <= hi):
            return float(probability)
    return 0.0


def _valid_calibration_entry(question_class: str) -> CalibrationEntry | None:
    """The shipped calibration entry for *question_class*, or ``None``.

    ``None`` for a record that cannot be loaded, carries no entry for this
    class, or carries one that does not :attr:`~CalibrationEntry.passes` --
    the same three conditions :func:`recommended_model_for_class` already
    treats as "no recommendation" (design §12.4: "If no tier passes, the
    class has no recommended tier"). Never raises.
    """
    try:
        record = load_calibration_record()
    except (CalibrationRecordError, OSError):
        return None
    entry = record.get(question_class)
    if entry is None or not entry.passes:
        return None
    return entry


def calibrated_probability_for_class(
    question_class: str,
    score: float,
    *,
    signal: str = SIGNAL_SELF_REPORTED,
) -> float:
    """:func:`calibrated_probability` against the SHIPPED record's entry.

    ``0.0`` when *question_class* has no valid calibration entry
    (:func:`_valid_calibration_entry`) -- the same fail-safe direction as an
    unmappable score.
    """
    entry = _valid_calibration_entry(question_class)
    if entry is None:
        return 0.0
    return calibrated_probability(entry, score, signal=signal)


def threshold_for_class(
    question_class: str,
    config: dict[str, Any] | None = None,
    *,
    store: storage.StorageFacade | None = None,
    location: str | None = None,
    as_of: str | None = None,
) -> float | None:
    """The calibrated-probability threshold for *question_class* (design §8.2).

    Precedence: the operator's ``librarian.attribution.thresholds.<class>``
    override (:func:`athenaeum.attribution_settings.resolve_attribution_thresholds`) >
    an APPROVED attribution-threshold proposal's ledger override (issue
    athenaeum#2219, design §8.3 — :func:`athenaeum.calibration.
    auto_apply_threshold_ledger_override_for`, keyed by
    :func:`athenaeum.calibration.attribution_threshold_action_id`) > the
    shipped calibration entry's own :attr:`~CalibrationEntry.threshold` >
    ``None``.

    The explicit-config override wins UNCONDITIONALLY, including over a
    missing or non-passing calibration entry: design §8.2 gives a
    deployment the override precisely so one that has run its own eval is
    not held to the shipped record, and setting it is an explicit operator
    act. The LEDGER override sits BELOW that (issue athenaeum#2219 AC5: "a
    ledger override that the threshold reader honours, BELOW explicit
    config") — a human APPROVING a drafted proposal is a real act too, just
    a lower-precedence one than hand-editing ``athenaeum.yaml``.

    *store* / *location* (default ``None``, meaning "consult no ledger override" —
    every pre-existing caller that omits it keeps today's two-layer
    behavior byte-for-byte) and *as_of* are threaded straight through to
    :func:`athenaeum.calibration.auto_apply_threshold_ledger_override_for`,
    whose own docstring carries the full ``as_of``-fences-in-flight-work
    contract (an approval dated after the item was already escalated never
    retroactively widens or narrows the floor that gated it).

    An override does NOT substitute for a calibration record. The threshold
    is compared against :func:`calibrated_probability_for_class`, which
    needs a valid entry to map a score at all, so a deployment that
    overrides the threshold without having run its own eval gets ``0.0``
    for every probability and a positive override that nothing can clear --
    every item goes to a human. That is the correct fail-safe direction:
    design §8.2's "a threshold is a calibrated probability, not a raw
    score".

    ``None`` means **"no valid calibration for this class"**, which per
    design §8.1 sends the item to a human. A calibration entry whose
    ``passes`` is ``false`` yields ``None`` rather than its stored
    ``threshold``: that threshold was never measured (today's shipped record
    carries ``threshold: 0.0`` with ``passes: false`` for every class, and a
    ``0.0`` threshold would auto-file EVERYTHING), so a non-passing entry
    must not yield an auto-filing threshold under any reading.
    """
    overrides = attribution_settings.resolve_attribution_thresholds(config)
    override = overrides.get(question_class)
    if override is not None:
        return float(override)
    if store is not None:
        ledger_override = auto_apply_threshold_ledger_override_for(
            attribution_threshold_action_id(question_class),
            store=store,
            location=location,
            config=config,
            as_of=as_of,
        )
        if ledger_override is not None:
            return ledger_override
    entry = _valid_calibration_entry(question_class)
    if entry is None:
        return None
    return entry.threshold


# ---------------------------------------------------------------------------
# The verdict memo (design §4.3)
# ---------------------------------------------------------------------------

#: Memo filename, on the contacts (excluded) surface beside the attribution
#: log and the suspect files (design §4.3).
ATTRIBUTION_MEMO_FILENAME = "_attribution_memo.jsonl"

#: Row-schema version, mirroring :data:`ATTRIBUTION_LOG_VERSION`.
ATTRIBUTION_MEMO_VERSION = 1


def default_attribution_memo_path(contacts_root: Path) -> Path:
    """Default memo path: ``<contacts_root>/_attribution_memo.jsonl``."""
    return Path(contacts_root) / ATTRIBUTION_MEMO_FILENAME


def _canonical_source_ref(source_ref: str | dict[str, Any] | None) -> str:
    """Deterministic string form of a *source_ref* for the memo key.

    ``source_ref`` is loose at this seam (design §4.1): a bare path string,
    a structured mapping, or ``None``. A canonical JSON dump with sorted
    keys makes all three deterministic and makes two dicts that differ only
    in key ORDER hash to the same memo key -- which is the correct answer,
    since they name the same source. ``default=str`` keeps an exotic value
    (a :class:`~pathlib.Path` a caller passed inside the mapping) from
    raising instead of memoising.
    """
    return json.dumps(source_ref, sort_keys=True, separators=(",", ":"), default=str)


def attribution_memo_key(
    *,
    value_key: str,
    target_uid: str,
    source_ref: str | dict[str, Any] | None,
    prompt_sha256: str,
    model: str,
) -> str:
    """The memo key: a stable digest over design §4.3's exact five components.

    ``(value_key, target_uid, source_ref, prompt_sha256, model)`` -- so a
    repeat of the same question under the same prompt and model is a hit,
    and a CHANGED prompt sha or model re-asks (both are part of the key, and
    both are resolvable before the call via
    :func:`attribution_call_identity`).

    Built from :func:`value_key_for`'s HMAC, never from the raw value, so
    the key is safe to read, diff and log without the excluded surface --
    the same property :func:`log_attribution_verdict`'s rows have.
    """
    payload = json.dumps(
        [
            value_key,
            target_uid,
            _canonical_source_ref(source_ref),
            prompt_sha256,
            model,
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def read_attribution_memo(memo_path: Path) -> dict[str, AttributionJudgement]:
    """Read the memo at *memo_path* into ``{key: judgement}``.

    Last-write-wins on a duplicate key: the file is append-only, so the LAST
    row for a key is the current answer. A malformed line (not JSON, not an
    object, missing its key, or carrying an out-of-vocabulary verdict) is
    logged at WARNING and SKIPPED -- never fatal. A memo is a cache; a
    corrupt row must cost one re-ask, not a run.

    Returns an empty mapping when the file does not exist.
    """
    resolved = Path(memo_path)
    entries: dict[str, AttributionJudgement] = {}
    try:
        text = _read_text_at(resolved)
    except _READ_ERRORS as exc:
        log.warning("pii_attribution: memo at %s unreadable (%s); treating as empty", resolved, exc)
        return {}
    if text is None:
        return {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except ValueError:
            log.warning("pii_attribution: skipping malformed memo line %d in %s", lineno, resolved)
            continue
        if not isinstance(row, dict):
            log.warning("pii_attribution: skipping non-object memo line %d in %s", lineno, resolved)
            continue
        key = row.get("key")
        verdict = row.get("verdict")
        if not isinstance(key, str) or not key:
            log.warning("pii_attribution: skipping keyless memo line %d in %s", lineno, resolved)
            continue
        if not isinstance(verdict, str) or verdict not in JUDGEMENT_VERDICTS:
            log.warning(
                "pii_attribution: skipping memo line %d in %s (verdict %r not in the vocabulary)",
                lineno,
                resolved,
                verdict,
            )
            continue
        owner_uid = row.get("owner_uid")
        alias_relation = row.get("alias_relation")
        quote = row.get("quote")
        try:
            score = float(row.get("score", 0.0))
        except (TypeError, ValueError):
            score = 0.0
        entries[key] = AttributionJudgement(
            verdict=verdict,
            owner_uid=owner_uid if isinstance(owner_uid, str) and owner_uid else None,
            alias_relation=(
                alias_relation
                if isinstance(alias_relation, str) and alias_relation in ALIAS_RELATIONS
                else None
            ),
            quote=quote if isinstance(quote, str) and quote else None,
            score=score,
            model=str(row.get("model") or ""),
            prompt_sha256=str(row.get("prompt_sha256") or ""),
        )
    return entries


def memo_lookup(
    context: AttributionContext,
    *,
    value_key: str,
    target_uid: str,
    source_ref: str | dict[str, Any] | None,
    prompt_sha256: str,
    model: str,
) -> AttributionJudgement | None:
    """The memoised judgement for this question, or ``None`` (design §6.1).

    A hit means **no model call at all** -- the lookup happens BEFORE the
    call, which is why :func:`attribution_call_identity` resolves the model
    and prompt sha up front.
    """
    key = attribution_memo_key(
        value_key=value_key,
        target_uid=target_uid,
        source_ref=source_ref,
        prompt_sha256=prompt_sha256,
        model=model,
    )
    return read_attribution_memo(default_attribution_memo_path(context.private_root)).get(key)


def is_memoisable_judgement(judgement: AttributionJudgement) -> bool:
    """Whether *judgement* is an ANSWER worth memoising (issue athenaeum#2212).

    The memo exists so one question is never re-spent (design §4.3). A
    fail-closed :data:`JUDGEMENT_UNCLEAR` is not an answer to that question
    — design §6.3 returns it for an API error, an unparseable response, an
    out-of-vocabulary verdict and a missing client alike. Memoising one
    makes a single transient 429 permanent: the pair is suppressed for its
    whole ``(value_key, target_uid, source_ref, prompt_sha256, model)``
    identity, the item sits in the human queue with no retry, and
    re-running the escalation — the design's own way back — can never
    re-ask. So a fail-closed ``unclear`` is NOT memoised, and the next
    escalation re-asks.

    Telling a fail-closed ``unclear`` from a model that genuinely answered
    "unclear": every fail-closed path in
    :func:`judge_contact_attribution` returns its local ``_unclear()``,
    which is exactly ``verdict="unclear"`` with the dataclass defaults for
    everything the response payload would otherwise fill in — ``score 0.0``
    and no ``owner_uid``/``alias_relation``/``quote``. So ANY of those being
    set proves the payload parsed, i.e. a real model answer, and that
    answer is memoised. A genuine ``unclear`` that happens to carry none of
    them is byte-indistinguishable from a failure, and is treated as a
    failure: one extra call on the next sweep, versus a permanently parked
    item that can never be re-asked. ``judge_contact_attribution`` itself is
    deliberately untouched — the discriminator reads its OUTPUT.
    """
    if judgement.verdict != JUDGEMENT_UNCLEAR:
        return True
    return bool(
        judgement.quote
        or judgement.owner_uid
        or judgement.alias_relation
        or judgement.score > 0.0
    )


def record_attribution_memo(
    context: AttributionContext,
    judgement: AttributionJudgement,
    *,
    value_key: str,
    target_uid: str,
    source_ref: str | dict[str, Any] | None,
) -> str:
    """Append *judgement* to the memo and return its key (design §4.3).

    Keyed on the judgement's OWN ``model``/``prompt_sha256``, so a row is
    always retrievable by the identity the call actually ran under.

    The row carries ``value_key``, never the value: the key's whole purpose
    is that one triple is never re-spent, and an HMAC answers that without
    the value. ``quote`` IS stored verbatim -- it is the model's own
    justification span and may echo the address -- which is in policy
    because this file lives on the excluded surface beside the suspect file,
    which already holds the value in cleartext (design §4.3). The *key* is
    still value-free, so the memo stays diffable without the surface.
    """
    key = attribution_memo_key(
        value_key=value_key,
        target_uid=target_uid,
        source_ref=source_ref,
        prompt_sha256=judgement.prompt_sha256,
        model=judgement.model,
    )
    row = {
        "v": ATTRIBUTION_MEMO_VERSION,
        "key": key,
        "value_key": value_key,
        "target_uid": target_uid,
        "source_ref": _canonical_source_ref(source_ref),
        "prompt_sha256": judgement.prompt_sha256,
        "model": judgement.model,
        "verdict": judgement.verdict,
        "owner_uid": judgement.owner_uid,
        "alias_relation": judgement.alias_relation,
        "quote": judgement.quote,
        "score": judgement.score,
        "at": now_iso(),
    }
    _append_row(default_attribution_memo_path(context.private_root), row)
    return key


# ---------------------------------------------------------------------------
# Recording the judgement on the parked suspect (design §7.1)
# ---------------------------------------------------------------------------

#: Frontmatter keys :func:`park_suspect` does not itself author but MUST
#: carry forward across a re-park (issue athenaeum#2212). A judgement
#: arrives strictly LATER than the park -- from the escalation, often on a
#: different run -- so without this list a routine observe-mode re-park by
#: any of the five writers would rebuild ``meta`` from its own inputs and
#: silently drop it.
#:
#: Why a separate :func:`record_suspect_judgement` rather than a
#: ``judgement=`` kwarg on :func:`park_suspect`: all five parking writers
#: call that function at the moment they decide NOT to file a value, and
#: none of them has a judgement to pass. Threading an always-``None``
#: argument through five call sites to serve one later caller inverts the
#: dependency. What :func:`park_suspect` genuinely must know is this list of
#: key NAMES -- not the judgement's shape, which stays this section's
#: business.
_SUSPECT_CARRIED_FORWARD_KEYS: tuple[str, ...] = (
    "judgement",
    suspect_records.PLACED_FIELD,
    suspect_records.PERSON_FIELD,
)

#: Discriminator on the attribution-log rows this section appends. A row
#: WITHOUT a ``kind`` key is a :func:`log_attribution_verdict` row -- the
#: pre-athenaeum#2212 shape, left byte-identical so an existing reader (the
#: observe-mode lint, design §9.2) is unaffected.
ATTRIBUTION_LOG_KIND_ESCALATION = "escalation"


def suspect_id_for(value_key: str, target_uid: str) -> str:
    """The suspect id for one (value, target) pair: ``<value_key>-<target_uid>``.

    The stem of :func:`_suspect_path`'s filename, which is what design §8.1
    means by "points to the suspect id" and what ``athenaeum attribution
    show <suspect-id>`` takes.
    """
    return f"{value_key}-{target_uid}"


#: A suspect id is a filename stem this module itself minted
#: (:func:`suspect_id_for`), but it arrives from a CLI argument, so it is
#: validated before it is joined to a path: hex ``value_key``, a ``-``, then
#: a uid of the ordinary slug/uid shape. Anything else is rejected rather
#: than resolved, so no ``..`` or absolute spelling can escape the suspects
#: directory.
_SUSPECT_ID_RE = re.compile(r"^[0-9a-f]{64}-[A-Za-z0-9][A-Za-z0-9._-]*$")


class SuspectIdError(ValueError):
    """A suspect id that is not a well-formed ``<value_key>-<target_uid>`` stem."""


def suspect_path_for_id(contacts_root: Path, suspect_id: str) -> Path:
    """The parked-suspect path for *suspect_id*, validated (design §4.3).

    Raises:
        SuspectIdError: if *suspect_id* is not a well-formed stem
            (:data:`_SUSPECT_ID_RE`). Validated rather than sanitised: the
            suspects directory is on the excluded surface, and a traversal
            attempt is a caller bug worth naming, not something to silently
            repair.
    """
    cleaned = (suspect_id or "").strip()
    if not _SUSPECT_ID_RE.match(cleaned):
        raise SuspectIdError(
            f"{suspect_id!r} is not a suspect id; expected "
            "<value_key>-<target_uid>, where value_key is the 64-character "
            "hex digest in the suspect filename"
        )
    return Path(contacts_root) / ATTRIBUTION_SUSPECTS_DIRNAME / f"{cleaned}.md"


@dataclass(frozen=True)
class ParkedSuspect:
    """One parked suspect, read back off the excluded surface (design §4.3).

    ``checks``/``candidates`` are the check IDS and candidate uids the park
    recorded. The park deliberately stores only check ids, not each check's
    own uids/labels (:func:`park_suspect`), so a suspect rebuilt from disk
    carries the fired-check SET and the UNION of candidates rather than the
    per-check attribution the live verdict had. That is enough for
    :func:`question_class_for` (which reads ids only) and for the escalation
    question's candidate list; see :func:`verdict_from_parked_suspect`.
    """

    suspect_id: str
    path: Path
    #: Empty when the private record the suspect names is gone or cannot be read.
    value: str
    value_key: str
    target_uid: str
    target_name: str | None
    writer: str
    source_ref: str | dict[str, Any] | None
    disposition: str
    checks: tuple[str, ...]
    candidates: tuple[str, ...]
    shadow: bool
    judgement: dict[str, Any] | None = None
    #: The person who stayed when the target was merged into another before it was placed.
    merged_into: str = ""


#: Gives the value of a suspect from its frontmatter (:func:`athenaeum.suspect_records.reader`).
SuspectReader = Callable[["dict[str, Any]"], str]


def _parked_suspect_from_path(
    path: Path, read: SuspectReader | None = None
) -> ParkedSuspect | None:
    try:
        text = _read_text_at(path)
    except _READ_ERRORS as exc:
        log.warning("pii_attribution: suspect at %s unreadable (%s); skipped", path, exc)
        return None
    if text is None:
        log.warning("pii_attribution: suspect at %s unreadable (gone); skipped", path)
        return None
    raw_meta, _ = parse_frontmatter(text)
    if not isinstance(raw_meta, dict):
        log.warning("pii_attribution: suspect at %s has no frontmatter; skipped", path)
        return None
    meta = cast("dict[str, Any]", raw_meta)
    value = (read or suspect_records.reader(None, None))(meta)
    value_key = str(meta.get("value_key") or "")
    target_uid = str(meta.get("target_uid") or "")
    named = bool(value) or suspect_records.RECORD_FIELD in meta
    if not named or not value_key or not target_uid:
        log.warning(
            "pii_attribution: suspect at %s is missing value/value_key/target_uid; skipped",
            path,
        )
        return None
    target_name_raw = meta.get("target_name")
    judgement = meta.get("judgement")
    return ParkedSuspect(
        suspect_id=path.stem,
        path=path,
        value=value,
        value_key=value_key,
        target_uid=target_uid,
        target_name=str(target_name_raw) if isinstance(target_name_raw, str) else None,
        writer=str(meta.get("writer") or ""),
        source_ref=meta.get("source"),
        disposition=str(meta.get("disposition") or ""),
        checks=tuple(str(c) for c in (meta.get("checks") or [])),
        candidates=tuple(str(c) for c in (meta.get("candidates") or [])),
        shadow=bool(meta.get("shadow", True)),
        judgement=judgement if isinstance(judgement, dict) else None,
        merged_into=str(meta.get(suspect_records.PERSON_FIELD) or ""),
    )


def read_suspect(
    contacts_root: Path, suspect_id: str, *, read: SuspectReader | None = None
) -> ParkedSuspect | None:
    """Read one parked suspect THROUGH the excluded-surface gate.

    The sanctioned read for a suspect, and the only place the raw value is
    shown (design §8.1: "A human who needs the value reads it through the
    one way out -- ``read_entity`` or ``athenaeum attribution show
    <suspect-id>``"). :func:`athenaeum.pii.read_entity` is the wrong seam
    for it: that reads an ENTITY's page joined to that entity's excluded
    RECORD, and a suspect is neither -- it is a parked (value, target) pair
    that may name an entity with no record and no page at all.

    So the gate, not the reader, is what is shared: this calls
    :func:`athenaeum.pii._require_readable_surface` before it opens
    anything, so an unreachable or unreadable surface raises
    :class:`~athenaeum.pii.ExcludedSurfaceUnavailable` instead of reporting
    a suspect as absent. A false "no such suspect" is exactly the
    fail-closed case that gate exists for.

    *read* gives the value, which is in the private record the suspect names
    (:func:`suspect_value_reader`). Without it only a file from before athenaeum#4517
    has one.

    Returns ``None`` only when the surface IS readable and no suspect file
    with that id exists.

    Raises:
        SuspectIdError: on a malformed *suspect_id*.
        athenaeum.pii.ExcludedSurfaceUnavailable: on an unreadable surface.
    """
    root = Path(contacts_root)
    path = suspect_path_for_id(root, suspect_id)
    pii._require_readable_surface(root, pii.PII_ENTITY_CLASS)
    files, name = _file_at(path)
    if files.meta(name) is None:
        return None
    return _parked_suspect_from_path(path, read)


def iter_parked_suspects(
    contacts_root: Path, *, shadow_only: bool = False, read: SuspectReader | None = None
) -> list[ParkedSuspect]:
    """Every parked suspect under *contacts_root*, in sorted filename order.

    Goes through the same :func:`athenaeum.pii._require_readable_surface`
    gate :func:`read_suspect` does, for the same fail-closed reason: an
    unreadable surface must raise rather than look like an empty backlog.
    A suspect file that is individually unreadable or malformed is logged
    and skipped (one bad file is not a run).

    *shadow_only* keeps only entries whose frontmatter says ``shadow:
    true`` -- design §9.1's observe-mode entries, which are what the
    shadow-escalation sweep acts on. A non-shadow entry was parked because
    something was actually ENFORCED (D1-narrow), and escalation has no
    question to ask about it.

    Returns a list, not a generator: the caller caps and counts, and a
    directory listing of parked suspects is small relative to the corpus
    scans this module already performs.
    """
    root = Path(contacts_root)
    pii._require_readable_surface(root, pii.PII_ENTITY_CLASS)
    suspects_dir = root / ATTRIBUTION_SUSPECTS_DIRNAME
    found: list[ParkedSuspect] = []
    for listed in dir_view(suspects_dir).files.list(recursive=False, pattern="*.md"):
        path = suspects_dir / listed.key.name
        suspect = _parked_suspect_from_path(path, read)
        if suspect is None:
            continue
        if shadow_only and not suspect.shadow:
            continue
        found.append(suspect)
    return found


def suspect_value_reader(context: AttributionContext) -> SuspectReader:
    """How the values of the suspects of *context* are read."""
    return suspect_records.reader(context.store, context.config)


#: How many suspects one run changes at most (athenaeum#4517).
SUSPECTS_CHANGED_PER_RUN = 500


def settle_suspect(
    context: AttributionContext, suspect_id: str, placed_on: str | None, person: str = ""
) -> None:
    """After a suspect was placed on the contact record of *placed_on*: write that down, and
    leave one copy of its value. A failure stops nothing, the next run does it.

    *person* is who stayed when the target was merged into another. Without *placed_on* only
    that is written down."""
    path = suspect_path_for_id(context.private_root, suspect_id)

    def plan(text: str | None) -> str | None:
        meta, body = parse_frontmatter(text or "")
        if text is None or not meta:
            return None
        said = {k: v for k, v in meta.items() if k != suspect_records.PERSON_FIELD}
        if placed_on:
            said[suspect_records.PLACED_FIELD] = placed_on
        if person:
            said[suspect_records.PERSON_FIELD] = person
        return None if said == meta else render_frontmatter(said) + "\n" + body.lstrip("\n")

    try:
        _read_modify_write(path, plan)
    except (*_READ_ERRORS, ConflictError, ValueError) as exc:
        log.warning("attribution: where a value went is not noted (%s)", type(exc).__name__)
        return
    _settle_file(path, replace(_records(context), index=None))


def suspect_has_value(context: AttributionContext, suspect_id: str) -> bool:
    """Whether the value of a suspect is kept for it, whatever a contact record loses."""
    text = _read_text_at(suspect_path_for_id(context.private_root, suspect_id))
    return _records(context).holds(parse_frontmatter(text or "")[0])


def already_placed(
    context: AttributionContext, value: str, person: str
) -> storage.HeldIn | None:
    """The contact record of *person* that has *value* now."""
    return _records(context).on_a_contact(value, {person})


def _needed_by_others(path: Path, owner: str) -> bool:
    """Whether another suspect with the value of the one at *path* is for somebody else than
    *owner*, and is not placed on that person. Such a one cannot rely on *owner*'s record."""
    value_key = path.name.partition("-")[0]
    for listed in dir_view(path.parent).files.list(recursive=False, pattern=f"{value_key}-*.md"):
        if listed.key.name != path.name:
            meta, _ = parse_frontmatter(_read_text_at(path.parent / listed.key.name) or "")
            if suspect_records.is_open(meta) and suspect_records.person_of(meta) != owner:
                return True
    return False


def _settle_file(path: Path, records: suspect_records.Records) -> bool:
    """Make the suspect file at *path* name the record of its value, and that record the
    contact record that has the value too. Whether anything was written."""

    def plan(text: str | None) -> str | None:
        meta = parse_frontmatter(text)[0] if text is not None else None
        value = meta.get("value") if isinstance(meta, dict) else None
        if text is None or not value or not isinstance(meta, dict):
            return None
        pointer = records.pointer_for(str(value), str(meta.get("target_uid") or ""))
        return None if pointer is None else suspect_records.refer(text, pointer)

    try:
        if _read_modify_write(path, plan):
            return True
        meta, _ = parse_frontmatter(_read_text_at(path) or "")
        return isinstance(meta, dict) and records.settle(
            meta, lambda owner: _needed_by_others(path, owner)
        )
    except (*_READ_ERRORS, ConflictError, StorageConfigError, ValueError) as exc:
        log.warning("attribution: a suspect is left for the next run (%s)", type(exc).__name__)
        return False


def settle_suspects(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    *,
    limit: int = SUSPECTS_CHANGED_PER_RUN,
) -> int:
    """Turn suspect files from before into references, and leave one copy of a value a contact
    record has too (athenaeum#4517): how many were changed, at most *limit*.

    Without the store's key nothing is changed, because no record could be found again.
    """
    try:
        key = storage.stored_key(store, config)
        place = storage.record_destination(store, config, page_type=pii.PII_ENTITY_CLASS)
        folder = _suspects_folders(store, config, place)[0]
        names = [m.key.name for m in dir_view(folder).files.list(recursive=False, pattern="*.md")]
    except (*_READ_ERRORS, StorageConfigError, ValueError) as exc:
        log.warning("attribution: suspects are left for the next run (%s)", type(exc).__name__)
        return 0
    if key is None or not names:
        return 0
    index = pii.ExcludedRecordIndex(place.root, filing=True)
    records = suspect_records.Records(store, config, key, place, index=index)
    changed = 0
    for name in names:
        if changed >= limit:
            break
        changed += _settle_file(folder / name, records)
    if changed:
        log.info("attribution: %d suspect(s) name the private record of their value now", changed)
    return changed


def _suspects_folders(
    store: storage.StorageFacade, config: dict[str, Any] | None, place: storage.Destination
) -> list[Path]:
    """The folders suspect files are in, the one in use first. Moves nothing."""
    roots = storage.attribution_roots_for_read(
        store, config, surface_class=pii.PII_ENTITY_CLASS, given=place
    )
    return [root / ATTRIBUTION_SUSPECTS_DIRNAME for root in roots]


def count_suspects_with_value(
    store: storage.StorageFacade, config: dict[str, Any] | None
) -> int:
    """How many suspect files hold the value itself (athenaeum#4517). Reads only."""
    place = storage.record_destination(store, config, page_type=pii.PII_ENTITY_CLASS)
    count = 0
    for folder in _suspects_folders(store, config, place):
        for listed in dir_view(folder).files.list(recursive=False, pattern="*.md"):
            try:
                meta, _ = parse_frontmatter(_read_text_at(folder / listed.key.name) or "")
            except UnicodeDecodeError:
                continue
            count += isinstance(meta, dict) and bool(meta.get("value"))
    return count


def verdict_from_parked_suspect(suspect: ParkedSuspect) -> AttributionVerdict:
    """Rebuild an :class:`AttributionVerdict` from a parked suspect.

    The park stores check IDS only, so each :class:`CheckEvidence` comes
    back with no ``uids``/``label`` and the candidate uids come back as the
    verdict's own ``candidates`` union. Deliberately NOT re-running
    :func:`check_contact_attribution`: that would append a fresh log row,
    and a re-check can legitimately answer ``pass`` now (a holder's page was
    deleted since), which is a different question from the one the park
    recorded. Escalation runs on the suspect that was parked (design §9.1).
    """
    return AttributionVerdict(
        disposition=suspect.disposition or DISPOSITION_SUSPECT,
        checks=tuple(CheckEvidence(check_id=c) for c in suspect.checks),
        candidates=suspect.candidates,
        value_key=suspect.value_key,
    )


def record_suspect_judgement(
    context: AttributionContext,
    *,
    suspect_id: str,
    question_class: str,
    judgement: AttributionJudgement,
    calibrated_p: float | None,
    threshold: float | None,
) -> Path | None:
    """Stamp *judgement* onto the parked suspect file (design §7.1).

    Design §7.1's ``other-unknown`` row -- "Recorded as a suspect with
    verdict ``other-unknown``, so a later page for the real owner can claim
    it" -- is the requirement; recording EVERY verdict is the
    generalisation, because the suspect file is then the audit record for
    what was asked and answered about this pair, whatever the answer was.

    Additive by construction: it adds exactly ONE frontmatter key
    (``judgement``), appended after everything :func:`park_suspect` writes,
    and that key is on :data:`_SUSPECT_CARRIED_FORWARD_KEYS` so a later
    re-park preserves it instead of rebuilding ``meta`` without it. Writes
    only when the rendered bytes change, which keeps
    :func:`park_suspect`'s idempotency property intact: re-recording the
    same judgement writes nothing.

    Returns the path written (or already correct), or ``None`` when no
    suspect file exists for *suspect_id* -- the escalation's own callers may
    hold a live verdict that was never parked (a direct unit call), and a
    missing park is not a reason to fail an escalation.
    """
    try:
        path = suspect_path_for_id(context.private_root, suspect_id)
    except SuspectIdError as exc:
        log.warning("pii_attribution: not recording a judgement (%s)", exc)
        return None
    judgement_entry: dict[str, Any] = {
        "verdict": judgement.verdict,
        "owner_uid": judgement.owner_uid,
        "alias_relation": judgement.alias_relation,
        "question_class": question_class,
        "calibrated_p": calibrated_p,
        "threshold": threshold,
        "model": judgement.model,
        "prompt_sha256": judgement.prompt_sha256,
        "at": now_iso(),
    }

    def plan(text: str | None) -> str | None:
        if text is None:
            return None
        raw_meta, body = parse_frontmatter(text)
        if not isinstance(raw_meta, dict):
            return None
        meta = cast("dict[str, Any]", raw_meta)
        merged: dict[str, Any] = dict(meta)
        merged["judgement"] = judgement_entry
        new_text = render_frontmatter(merged) + "\n" + body
        if new_text == text:
            return None
        # Compare on everything except the judgement's own timestamp, so
        # re-recording an UNCHANGED judgement writes nothing -- the same
        # idempotency property `park_suspect` has, applied to this key.
        existing_judgement = meta.get("judgement")
        if isinstance(existing_judgement, dict):
            a = {k: v for k, v in existing_judgement.items() if k != "at"}
            b = {k: v for k, v in judgement_entry.items() if k != "at"}
            if a == b:
                return None
        return new_text

    files, name = _file_at(path)
    if files.meta(name) is None:
        return None
    _read_modify_write(path, plan)
    return path


def log_attribution_escalation(
    context: AttributionContext,
    *,
    value_key: str,
    target_uid: str,
    writer: str,
    question_class: str,
    judgement: AttributionJudgement,
    calibrated_p: float | None,
    threshold: float | None,
    above_threshold: bool,
    memo_hit: bool,
    placement: "pii.ContactPlacement | None",
    queued: bool,
    mode: str = "observe",
) -> None:
    """Append one escalation row to the attribution log. Carries no value.

    Design §9.2: observe mode must produce "shadow escalation verdicts and
    their calibrated probabilities". This is that row. Every field is a key,
    a uid, a class name, a model id or a number -- never the value, so the
    log stays safe to read without the excluded surface, exactly like
    :func:`log_attribution_verdict`'s rows.
    """
    row: dict[str, Any] = {
        "v": ATTRIBUTION_LOG_VERSION,
        "kind": ATTRIBUTION_LOG_KIND_ESCALATION,
        "value_key": value_key,
        "target_uid": target_uid,
        "writer": writer,
        "question_class": question_class,
        "verdict": judgement.verdict,
        "owner_uid": judgement.owner_uid,
        "alias_relation": judgement.alias_relation,
        "score": judgement.score,
        "calibrated_p": calibrated_p,
        "threshold": threshold,
        "above_threshold": above_threshold,
        "memo_hit": memo_hit,
        "model": judgement.model,
        "prompt_sha256": judgement.prompt_sha256,
        "placement": placement.outcome if placement is not None else None,
        "placed_uid": placement.placed_uid if placement is not None else None,
        "placed_field": placement.field if placement is not None else None,
        "usage_class": placement.usage_class if placement is not None else None,
        "queued": queued,
        "mode": mode,
        "at": now_iso(),
    }
    _append_row(default_attribution_log_path(context.private_root), row)


# ---------------------------------------------------------------------------
# The escalation entry point (design §6, §7, §8)
# ---------------------------------------------------------------------------

#: Checks whose evidence names a HOLDER of the value (design §6.2: "other
#: uids that hold or name the value (D2, D4, C1)").
_HOLDER_CHECK_IDS: frozenset[str] = frozenset(
    {CHECK_D2_HELD_ELSEWHERE, CHECK_D4_FAN_OUT, CHECK_C1_INLINE_ELSEWHERE}
)

#: Checks whose evidence names a CANDIDATE owner (design §6.2: "uids the
#: C2/C3 evidence points at").
_CANDIDATE_CHECK_IDS: frozenset[str] = frozenset(
    {CHECK_C2_LOCAL_PART_NAMES_OTHER, CHECK_C3_SOURCE_CONTEXT}
)


@dataclass(frozen=True)
class AttributionMergeProposal:
    """The same-entity merge intent an L4 caller adapts onto the merge queue.

    Design §7.1: a ``same-entity`` verdict is a dedupe question, not an
    alias, so it goes to ``pending_merges.write_pending_merge`` and NO
    contact value is written. ``pending_merges`` is L4, so this module can
    neither import it nor call it: the caller injects a proposer and this
    dataclass records, verbatim, the arguments
    :func:`athenaeum.pii.place_contact_value` passed to it.

    ``rationale`` already carries the MASKED value (the executor builds it
    with :func:`athenaeum.pii.mask_contact_address`) and is the only field
    safe to render into ``_pending_merges.md``, which lives in the wiki.
    ``value`` is the RAW value, carried so an adapter can key the proposal
    on the excluded surface -- it must never reach the merge block body.
    """

    target_uid: str
    owner_uid: str
    value: str
    rationale: str


@dataclass(frozen=True)
class EscalationOutcome:
    """What :func:`escalate_contact_attribution_suspect` did for one suspect.

    ``escalated`` is ``False`` only when the verdict was not ``suspect`` --
    design §6.1's "a ``pass`` or ``non-personal`` verdict makes no model
    call". Everything else (including a fail-closed ``unclear``) escalated.

    ``placement`` is the :class:`athenaeum.pii.ContactPlacement` the
    executor returned, or ``None`` when the executor was never reached (the
    item went straight to the human queue). In observe mode its ``outcome``
    is :data:`athenaeum.pii.PLACEMENT_PROPOSED` and it describes the
    placement the apply path WOULD have made.

    ``merge_proposal`` is populated only when the executor actually called
    an injected proposer -- that is, apply mode, a ``same-entity`` verdict
    at or above threshold, and a caller-supplied ``propose_merge``. In
    observe mode the executor calls nothing and builds no rationale, so it
    stays ``None`` and the proposed merge is readable from ``placement``
    (``verdict == "same-entity"``, ``placed_uid`` = the owner).
    """

    escalated: bool
    question_class: str | None = None
    judgement: AttributionJudgement | None = None
    calibrated_p: float | None = None
    threshold: float | None = None
    above_threshold: bool = False
    memo_hit: bool = False
    placement: "pii.ContactPlacement | None" = None
    queue_items: tuple[EscalationItem, ...] = ()
    merge_proposal: AttributionMergeProposal | None = None
    suspect_id: str | None = None
    reason: str = ""


def _entity_brief_for_uid(context: AttributionContext, uid: str) -> EntityBrief:
    """Build an :class:`EntityBrief` for *uid* from the indexes in *context*.

    Falls back to ``name=uid`` when the uid resolves to no wiki page: a
    holder uid can legitimately have no page (design §10.3's orphaned
    records), and the judge is better served by a bare uid than by a brief
    this function refused to build. ``employer_domain_hints`` comes from
    :func:`_target_own_domains` -- the only deterministic domain signal this
    module has, for the reason that function's own docstring gives.
    """
    name = uid
    page_type: str | None = None
    aliases: tuple[str, ...] = ()
    page_path = (
        context.entity_index.get_by_uid(uid) if context.entity_index is not None else None
    )
    if page_path is not None:
        meta = pii.read_bounce_record(page_path)
        raw_name = meta.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            name = raw_name.strip()
        raw_type = meta.get("type")
        if isinstance(raw_type, str) and raw_type.strip():
            page_type = raw_type.strip()
        aliases = tuple(
            str(a).strip()
            for a in (meta.get("aliases") or [])
            if isinstance(a, str) and a.strip()
        )
    return EntityBrief(
        uid=uid,
        name=name,
        type=page_type,
        aliases=aliases,
        employer_domain_hints=tuple(sorted(_target_own_domains(context, uid))),
    )


def _source_excerpt_for(
    context: AttributionContext,
    value: str,
    source_ref: str | dict[str, Any] | None,
) -> str | None:
    """A window of the cited source around each occurrence of *value* (§6.2).

    Reuses the C3 machinery rather than reimplementing it:
    :func:`_extract_source_candidate_path` names the path without touching
    the filesystem, :func:`_resolve_source_text` reads it (``None`` for a
    source that no longer exists or is not UTF-8 text), and
    :func:`_value_occurrences` locates every verbatim occurrence through the
    same token detectors the PII lint uses. The window is
    :attr:`~AttributionContext.context_window_chars` characters each side
    (the existing ``librarian.attribution.context_window_chars`` knob);
    overlapping windows are merged so one span is not emitted twice.

    Returns ``None`` when there is no source, it cannot be read, or the
    value does not appear in it. The last case is C3's own "the value is
    absent from it" branch: there is no window around an occurrence that
    does not exist, and inventing one (the head of the file, say) would
    hand the judge text with no established relationship to the value.

    **Not fenced here.** :func:`_build_question_user_message` already wraps
    ``AttributionQuestion.source_excerpt`` in its own
    :func:`~athenaeum.prompt_safety.fence_untrusted` region with the
    ``source_excerpt`` tag and :data:`_SOURCE_EXCERPT_MAX_CHARS` budget, so
    fencing again here would nest delimiters inside a fence and make the
    boundary harder, not easier, for a model to respect.
    """
    path = _extract_source_candidate_path(source_ref)
    if path is None:
        return None
    text = _resolve_source_text(path)
    if text is None:
        return None
    spans = _value_occurrences(text, value)
    if not spans:
        return None
    window = max(1, int(context.context_window_chars))
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        lo = max(0, start - window)
        hi = min(len(text), end + window)
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return "\n...\n".join(text[lo:hi] for lo, hi in merged)


def build_attribution_question(
    context: AttributionContext,
    value: str,
    verdict: AttributionVerdict,
    *,
    target_uid: str,
    target_name: str | None,
    target_type: str | None,
    source_ref: str | dict[str, Any] | None,
) -> AttributionQuestion:
    """Assemble design §6.2's :class:`AttributionQuestion` from a verdict.

    Holders are the uids on D2/D4/C1 evidence; candidates are the uids on
    C2/C3 evidence. Any uid in :attr:`AttributionVerdict.candidates` that
    appears on NEITHER (which is every candidate of a verdict rebuilt from a
    parked suspect, where per-check uids were not stored) is added to the
    candidates, because the design's candidate list is "uids the evidence
    points at as possible owners" and a parked union is still exactly that.
    A uid already named as a holder is never repeated as a candidate.
    """
    holder_uids: list[str] = []
    candidate_uids: list[str] = []
    for check in verdict.checks:
        bucket = (
            holder_uids
            if check.check_id in _HOLDER_CHECK_IDS
            else candidate_uids
            if check.check_id in _CANDIDATE_CHECK_IDS
            else None
        )
        if bucket is None:
            continue
        for uid in check.uids:
            if uid and uid not in holder_uids and uid not in candidate_uids:
                bucket.append(uid)
    for uid in verdict.candidates:
        if uid and uid not in holder_uids and uid not in candidate_uids:
            candidate_uids.append(uid)
    return AttributionQuestion(
        value=value,
        target=EntityBrief(
            uid=target_uid,
            name=target_name or target_uid,
            type=target_type,
            employer_domain_hints=tuple(sorted(_target_own_domains(context, target_uid))),
        ),
        holders=tuple(_entity_brief_for_uid(context, uid) for uid in holder_uids),
        candidates=tuple(_entity_brief_for_uid(context, uid) for uid in candidate_uids),
        checks=verdict.checks,
        source_excerpt=_source_excerpt_for(context, value, source_ref),
    )


def _format_brief_for_queue(brief: EntityBrief) -> str:
    return f"{brief.name} (uid={brief.uid})"


def _build_queue_item(
    *,
    question: AttributionQuestion,
    value: str,
    target_uid: str,
    question_class: str,
    judgement: AttributionJudgement,
    calibrated_p: float | None,
    threshold: float | None,
    suspect_id: str,
    source_ref: str | dict[str, Any] | None,
    origin_writer: str,
    reason: str,
) -> EscalationItem:
    """Render design §8.1's human-queue item for one unsettled suspect.

    ``conflict_type="ambiguous"``, so it reaches a human through the
    existing ``tiers.tier4_escalate`` path and appears in
    ``decisions.list_pending_decisions``.

    The value is MASKED (:func:`athenaeum.pii.mask_contact_address`) in both
    the description and ``entity_name`` -- the same discipline
    ``tier0_marks.record_correspondent_contact`` already applies, and for the
    same reason: ``_pending_questions.md`` lives in the wiki, so the raw
    value must never reach it (design §8.1). The masked form is
    deliberately NOT a syntactically valid address either, so the rendered
    block cannot be re-detected as a fresh inline contact token (see
    :func:`athenaeum.pii.mask_contact_address`'s own docstring).
    """
    masked = pii.mask_contact_address(value)
    holders = ", ".join(_format_brief_for_queue(b) for b in question.holders) or "(none)"
    candidates = ", ".join(_format_brief_for_queue(b) for b in question.candidates) or "(none)"
    fired = ", ".join(c.check_id for c in question.checks) or "(none)"
    probability = "unmeasured" if calibrated_p is None else f"{calibrated_p:.3f}"
    threshold_text = (
        "none (no valid calibration for this class)" if threshold is None else f"{threshold:.3f}"
    )
    source_text = "(none recorded)" if source_ref is None else str(source_ref)
    description = (
        f"Attribution could not be settled for the contact value {masked} "
        f"headed for {_format_brief_for_queue(question.target)}.\n\n"
        f"- Reason it needs a human: {reason}\n"
        f"- Question class: {question_class}\n"
        f"- Checks that fired: {fired}\n"
        f"- Other uids holding or naming the value: {holders}\n"
        f"- Candidate owners the evidence points at: {candidates}\n"
        f"- Model verdict: {judgement.verdict}"
        f"{f' (owner {judgement.owner_uid})' if judgement.owner_uid else ''}"
        f"{f' (relation {judgement.alias_relation})' if judgement.alias_relation else ''}\n"
        f"- Calibrated probability: {probability} (class threshold: {threshold_text})\n"
        f"- Raw confidence signal: {judgement.score:.3f} "
        f"(model {judgement.model or 'unresolved'})\n"
        f"- Original source: {source_text} (writer: {origin_writer or 'unknown'})\n"
        f"- Suspect id: {suspect_id}\n\n"
        f"The value is shown masked because this file lives in the wiki. Read it with "
        f"`athenaeum attribution show {suspect_id}`, and answer with "
        f"`athenaeum attribution place {suspect_id} --as own|other:<uid>|"
        f"alias:<relation>|merge:<uid>`."
    )
    return EscalationItem(
        raw_ref=f"attribution-suspect:{suspect_id}",
        entity_name=f"{question.target.name} / {masked}",
        conflict_type="ambiguous",
        description=description,
    )


def escalate_contact_attribution_suspect(
    context: AttributionContext,
    value: str,
    verdict: AttributionVerdict,
    *,
    target_uid: str,
    target_name: str | None = None,
    target_type: str | None = None,
    source_ref: str | dict[str, Any] | None = None,
    writer: str = WRITER_RE_ATTRIBUTION,
    client: "LLMBackend | None" = None,
    config: dict[str, Any] | None = None,
    usage: TokenUsage | None = None,
    apply: bool = False,
    suspect_id: str | None = None,
    propose_merge: "Callable[..., Any] | None" = None,
    index: "pii.ExcludedRecordIndex | None" = None,
) -> EscalationOutcome:
    """Escalate one ``suspect`` verdict, and file or queue the answer.

    The join between the deterministic seam (:func:`check_contact_attribution`),
    the measured tier (:func:`judge_contact_attribution`) and the placement
    executor (:func:`athenaeum.pii.place_contact_value`).

    **Suspect only** (design §6.1): a :data:`DISPOSITION_PASS` or
    :data:`DISPOSITION_NON_PERSONAL` verdict returns immediately with
    ``escalated=False`` and makes NO model call -- not even a memo read.

    **Order of operations.** Question class, then the ``(model,
    prompt_sha256)`` identity, then the memo LOOKUP, and only on a miss the
    model call. A hit costs no call at all (design §6.1). The answer is
    memoised only when it IS an answer: a fail-closed ``unclear`` is not
    recorded, so a transient API failure cannot permanently suppress
    re-asking this question (issue athenaeum#2212, see
    :func:`is_memoisable_judgement`).

    **At or above threshold** the judgement goes to the placement executor
    with ``decided_by="model"``, the design §7.2 re-check bound to this
    ``context``, and ``apply`` passed straight through. Every caller in
    issue athenaeum#2212 passes ``apply=False``, so the executor reports the
    placement it WOULD have made and writes nothing; athenaeum#2220 flips
    that.

    **Below threshold, or unsettled, it goes to a human** as an
    :class:`~athenaeum.models.EscalationItem` with
    ``conflict_type="ambiguous"`` on :attr:`EscalationOutcome.queue_items`,
    for an L4 caller to pass to ``tiers.tier4_escalate``. The triggers are
    design §8.1's, plus the two malformed-answer guards below:

    - the calibrated probability is below the class threshold;
    - the judgement is :data:`JUDGEMENT_UNCLEAR` -- which is also what a
      failed call, an unparseable answer and a missing client all yield
      (design §6.3), so "unclear" and "the call failed" are one trigger
      rather than two;
    - the class has no valid calibration, so the threshold is ``None``;
    - the re-check returned ``suspect``
      (:data:`athenaeum.pii.PLACEMENT_QUEUED`) -- which "goes straight to
      the human queue and never back to the model" (design §7.2), a
      guarantee the executor keeps structurally by having no model access;
    - an ``alias`` verdict carrying no valid ``alias_relation``;
    - an ``other-known`` or ``same-entity`` verdict carrying no
      ``owner_uid``.

    The last two are **fail-closed** reads of design §6.3 rather than
    optional hardening. :func:`judge_contact_attribution` nulls an
    out-of-vocabulary ``alias_relation``, and
    :func:`athenaeum.pii.place_contact_value` RAISES ``ValueError`` on an
    ``alias`` verdict with no relation; routing a malformed answer to the
    executor would therefore let one bad model response abort a pipeline
    run. A malformed answer is exactly what a human should see.

    **Never raises.** Any unexpected failure anywhere above is logged and
    degraded to the human queue with a fail-closed ``unclear`` judgement
    (design §6.3) -- the whole point of this seam is that nothing is written
    on an answer the system could not establish.

    Args:
        apply: ``False`` (the default) is observe/shadow mode. Threaded
            verbatim into the executor.
        suspect_id: Defaults to :func:`suspect_id_for`'s
            ``<value_key>-<target_uid>`` stem, which is the parked file's
            own name.
        propose_merge: The L4 adapter onto
            ``pending_merges.write_pending_merge``. ``None`` (the default)
            means a ``same-entity`` verdict in apply mode writes nothing at
            all and reports :data:`athenaeum.pii.PLACEMENT_SKIPPED` --
            never a contact write instead.
        index: An already-built :class:`~athenaeum.pii.ExcludedRecordIndex`
            for the executor's record resolve. Defaults to ``None``
            (resolve fresh), deliberately NOT to
            :attr:`AttributionContext.excluded_index`: a placement WRITES,
            and a run-scoped index built before that write would not see a
            record a previous placement in the same sweep just minted.
    """
    resolved_suspect_id = suspect_id or suspect_id_for(verdict.value_key, target_uid)
    if verdict.disposition != DISPOSITION_SUSPECT:
        return EscalationOutcome(
            escalated=False,
            suspect_id=resolved_suspect_id,
            reason=(
                f"disposition {verdict.disposition!r} is not "
                f"{DISPOSITION_SUSPECT!r}; no model call (design §6.1)"
            ),
        )
    try:
        return _escalate_suspect_inner(
            context,
            value,
            verdict,
            target_uid=target_uid,
            target_name=target_name,
            target_type=target_type,
            source_ref=source_ref,
            writer=writer,
            client=client,
            config=config,
            usage=usage,
            apply=apply,
            suspect_id=resolved_suspect_id,
            propose_merge=propose_merge,
            index=index,
        )
    except local.UnboundStoreWrite:
        # A writer running outside its store (athenaeum#3646) is not an answer the
        # system could not establish: queueing it for a human would hide it, and the
        # queue write would be refused too. It surfaces to the caller.
        raise
    except Exception as exc:
        # Fail closed, never raise (design §6.3): nothing is written on an
        # answer the system could not establish, and the item goes to a human.
        log.warning(
            "pii_attribution: escalation for suspect %s failed (%s); "
            "sending it to the human queue",
            resolved_suspect_id,
            exc,
            exc_info=True,
        )
        question_class = question_class_for(verdict.checks)
        judgement = AttributionJudgement(verdict=JUDGEMENT_UNCLEAR, score=0.0)
        question = AttributionQuestion(
            value=value,
            target=EntityBrief(uid=target_uid, name=target_name or target_uid, type=target_type),
            checks=verdict.checks,
        )
        item = _build_queue_item(
            question=question,
            value=value,
            target_uid=target_uid,
            question_class=question_class,
            judgement=judgement,
            calibrated_p=None,
            threshold=None,
            suspect_id=resolved_suspect_id,
            source_ref=source_ref,
            origin_writer=writer,
            reason=f"the escalation itself failed ({type(exc).__name__}); fail-closed",
        )
        return EscalationOutcome(
            escalated=True,
            question_class=question_class,
            judgement=judgement,
            queue_items=(item,),
            suspect_id=resolved_suspect_id,
            reason="escalation raised; fail-closed to the human queue (design §6.3)",
        )


def _escalate_suspect_inner(
    context: AttributionContext,
    value: str,
    verdict: AttributionVerdict,
    *,
    target_uid: str,
    target_name: str | None,
    target_type: str | None,
    source_ref: str | dict[str, Any] | None,
    writer: str,
    client: "LLMBackend | None",
    config: dict[str, Any] | None,
    usage: TokenUsage | None,
    apply: bool,
    suspect_id: str,
    propose_merge: "Callable[..., Any] | None",
    index: "pii.ExcludedRecordIndex | None",
) -> EscalationOutcome:
    """The body of :func:`escalate_contact_attribution_suspect`.

    Split out so the public function is a thin, auditable fail-closed
    wrapper: the ``try`` block is the WHOLE body, and no later edit can add
    a step that accidentally sits outside it.
    """
    question_class = question_class_for(verdict.checks)
    model, prompt_sha256 = attribution_call_identity(question_class, config)

    judgement = memo_lookup(
        context,
        value_key=verdict.value_key,
        target_uid=target_uid,
        source_ref=source_ref,
        prompt_sha256=prompt_sha256,
        model=model,
    )
    memo_hit = judgement is not None
    question = build_attribution_question(
        context,
        value,
        verdict,
        target_uid=target_uid,
        target_name=target_name,
        target_type=target_type,
        source_ref=source_ref,
    )
    if judgement is None:
        judgement = judge_contact_attribution(question, client, config, usage)
        # Issue athenaeum#2212: a fail-closed `unclear` is NOT an answer, so
        # it is not memoised -- memoising one makes a single transient 429
        # permanent for this (value_key, target_uid, source_ref,
        # prompt_sha256, model) identity. See
        # :func:`is_memoisable_judgement` for how a failure is told apart
        # from a model that genuinely answered "unclear".
        if is_memoisable_judgement(judgement):
            record_attribution_memo(
                context,
                judgement,
                value_key=verdict.value_key,
                target_uid=target_uid,
                source_ref=source_ref,
            )

    calibrated_p = calibrated_probability_for_class(question_class, judgement.score)
    threshold = threshold_for_class(
        question_class,
        config,
        store=context.store,
        location=context.location,
    )
    above_threshold = threshold is not None and calibrated_p >= threshold

    record_suspect_judgement(
        context,
        suspect_id=suspect_id,
        question_class=question_class,
        judgement=judgement,
        calibrated_p=calibrated_p,
        threshold=threshold,
    )

    queue_reason: str | None = None
    if judgement.verdict == JUDGEMENT_UNCLEAR:
        queue_reason = (
            "the judgement is unclear, or the call failed or was never made "
            "(escalation fails closed, design §6.3)"
        )
    elif threshold is None:
        queue_reason = (
            "this question class has no valid calibration record, so there is "
            "no threshold to clear (design §8.1)"
        )
    elif judgement.verdict == JUDGEMENT_ALIAS and judgement.alias_relation not in ALIAS_RELATIONS:
        queue_reason = (
            "the model answered 'alias' with no valid identifier relation; "
            "filing an alias with no stored relation would lose the only "
            "record of why the address is there (design §6.3)"
        )
    elif (
        judgement.verdict in (JUDGEMENT_OTHER_KNOWN, JUDGEMENT_SAME_ENTITY)
        and not judgement.owner_uid
    ):
        queue_reason = (
            f"the model answered {judgement.verdict!r} without naming an "
            "owner uid, so there is no record to re-attribute to (design §6.3)"
        )
    elif not above_threshold:
        queue_reason = (
            f"the calibrated probability ({calibrated_p:.3f}) is below this "
            f"class's threshold ({threshold:.3f}) (design §8.1)"
        )

    placement: "pii.ContactPlacement | None" = None
    merge_proposal: AttributionMergeProposal | None = None
    if queue_reason is None:
        captured: list[AttributionMergeProposal] = []

        def _recheck(recheck_value: str, **kwargs: Any) -> AttributionVerdict:
            return check_contact_attribution(recheck_value, context=context, **kwargs)

        def _propose(
            *, target_uid: str, owner_uid: str, value: str, rationale: str
        ) -> Any:
            captured.append(
                AttributionMergeProposal(
                    target_uid=target_uid,
                    owner_uid=owner_uid,
                    value=value,
                    rationale=rationale,
                )
            )
            assert propose_merge is not None  # only injected when non-None
            return propose_merge(
                target_uid=target_uid,
                owner_uid=owner_uid,
                value=value,
                rationale=rationale,
            )

        placement = pii.place_contact_value(
            context.contacts_place,
            value,
            verdict=judgement.verdict,
            target_uid=target_uid,
            target_name=target_name,
            owner_uid=judgement.owner_uid,
            owner_name=(
                _entity_brief_for_uid(context, judgement.owner_uid).name
                if judgement.owner_uid
                else None
            ),
            alias_relation=judgement.alias_relation,
            original_source=source_ref,
            writer=WRITER_RE_ATTRIBUTION,
            model=judgement.model,
            prompt_sha256=judgement.prompt_sha256,
            calibrated_p=calibrated_p,
            decided_by="model",
            observed_at=now_iso(),
            apply=apply,
            recheck=_recheck,
            propose_merge=_propose if propose_merge is not None else None,
            index=index,
        )
        if placement.path is not None:
            settle_suspect(context, suspect_id, placement.placed_uid)
        merge_proposal = captured[0] if captured else None
        if placement.outcome == pii.PLACEMENT_QUEUED:
            queue_reason = (
                "the design §7.2 re-check returned 'suspect', so the placement "
                "would itself create a fresh conflict; it never goes back to a model"
            )
        elif (
            apply
            and context.store is not None
            and local.probe(context.store.directory("wiki", location=context.location)).is_dir
        ):
            # Issue athenaeum#2219, design §8.3: audit-sample this
            # above-threshold placement into the calibration ledger. Called
            # unconditionally on every verdict that reached the executor
            # (not just the three watched ones) -- sample_tier_decision's
            # own `_WATCHED_VERDICT` gate is what filters `other-unknown` /
            # `same-entity` / `non-personal` out, exactly mirroring how T1's
            # single call site trusts that same gate rather than
            # pre-filtering by verdict itself.
            #
            # ``apply``-gated (issue athenaeum#2212's shadow/observe mode is
            # NOT sampled): the issue's own motivation is calibration
            # against "the live decisions the system actually makes", and
            # in observe mode nothing is actually made -- every current
            # caller passes ``apply=False`` (athenaeum#2220 flips that), so
            # this sampler is correctly inert in production until then,
            # same as `escalate_shadow_suspects`'s own "files nothing,
            # changes nothing" contract already asserts
            # (`tests/test_attribution_escalation.py::
            # TestShadowSweepObserveMode`). *reason* never carries the raw
            # value (design §8.1's masking discipline, extended to this
            # ledger too) -- only the masked address and the measured
            # numbers a human reviewing the item needs.
            sample_tier_decision(
                context.store,
                location=context.location,
                tier=ATTRIBUTION_TIER_NAME,
                verdict=judgement.verdict,
                proposal_id=suspect_id,
                reason=(
                    f"{question_class} placement of {pii.mask_contact_address(value)} "
                    f"-> {placement.verdict!r} on {placement.placed_uid or target_uid} "
                    f"(calibrated_p={calibrated_p:.3f}, threshold={threshold:.3f})"
                ),
                config=config,
                applied=placement.outcome == pii.PLACEMENT_FILED,
                question_class=question_class,
                uids=[target_uid, placement.placed_uid or ""],
            )

    queue_items: tuple[EscalationItem, ...] = ()
    if queue_reason is not None:
        queue_items = (
            _build_queue_item(
                question=question,
                value=value,
                target_uid=target_uid,
                question_class=question_class,
                judgement=judgement,
                calibrated_p=calibrated_p,
                threshold=threshold,
                suspect_id=suspect_id,
                source_ref=source_ref,
                origin_writer=writer,
                reason=queue_reason,
            ),
        )

    log_attribution_escalation(
        context,
        value_key=verdict.value_key,
        target_uid=target_uid,
        writer=writer,
        question_class=question_class,
        judgement=judgement,
        calibrated_p=calibrated_p,
        threshold=threshold,
        above_threshold=above_threshold,
        memo_hit=memo_hit,
        placement=placement,
        queued=bool(queue_items),
        mode="enforce" if apply else "observe",
    )
    return EscalationOutcome(
        escalated=True,
        question_class=question_class,
        judgement=judgement,
        calibrated_p=calibrated_p,
        threshold=threshold,
        above_threshold=above_threshold,
        memo_hit=memo_hit,
        placement=placement,
        queue_items=queue_items,
        merge_proposal=merge_proposal,
        suspect_id=suspect_id,
        reason=queue_reason or "at or above threshold; handed to the placement executor",
    )


# ---------------------------------------------------------------------------
# Attribution audit review (issue athenaeum#2219, design §8.3)
# ---------------------------------------------------------------------------


class AttributionAuditReviewError(ValueError):
    """*audit_id* names no pending ATTRIBUTION audit item."""


@dataclass(frozen=True)
class AttributionAuditReviewOutcome:
    """What one :func:`record_attribution_audit_review` call did.

    ``review`` is always :func:`athenaeum.calibration.record_audit_review`'s
    own return value -- the calibration signal is recorded either way.
    ``placement`` is ``None`` on a CONFIRM (human_verdict matches the
    sampled verdict; nothing else happens) and the
    :class:`athenaeum.pii.ContactPlacement` the re-file produced on an
    OVERTURN.
    """

    review: dict[str, Any]
    placement: "pii.ContactPlacement | None"

    @property
    def overturned(self) -> bool:
        return bool(self.review.get("overturned"))


def record_attribution_audit_review(
    context: AttributionContext,
    *,
    audit_id: str,
    human_verdict: str,
    owner_uid: str | None = None,
    owner_name: str | None = None,
    alias_relation: str | None = None,
    note: str = "",
    propose_merge: "Callable[..., Any] | None" = None,
    index: "pii.ExcludedRecordIndex | None" = None,
) -> AttributionAuditReviewOutcome:
    """Record a human's confirm/overturn of a sampled ATTRIBUTION audit item
    (issue athenaeum#2219, design §8.3).

    **Confirm** (*human_verdict* equals the sampled item's own ``verdict``):
    records the review via :func:`athenaeum.calibration.record_audit_review`
    and does nothing else -- the SAME "a confirm changes nothing" contract
    T1/T2 audits already have.

    **Overturn** (*human_verdict* differs): records the SAME calibration
    signal first, THEN re-files the value through the placement executor
    (:func:`athenaeum.pii.place_contact_value`) with the human's answer,
    ``decided_by="human"`` and ``apply=True`` -- mirroring
    :mod:`athenaeum._cmd_attribution`'s own ``place`` command, which is the
    SAME shape for the SAME reason: the audit record's ``proposal_id`` IS
    the parked suspect's id (see the sampler's call site in
    :func:`_escalate_suspect_inner`), so the raw value is read back through
    the one documented way out (:func:`read_suspect`) rather than ever
    having been stored in the calibration ledger, which lives in the wiki
    (design §8.1's masking discipline).

    *owner_uid* / *owner_name* / *alias_relation* are required exactly when
    *human_verdict* needs them (``other-known``/``same-entity`` need
    ``owner_uid``; ``alias`` needs ``alias_relation``) -- unsupplied, they
    reach :func:`athenaeum.pii.place_contact_value` as ``None`` and that
    function's own existing validation (skip / raise) applies unchanged.

    Raises:
        AttributionAuditReviewError: *audit_id* is not a pending item with
            ``tier`` :data:`athenaeum.calibration.ATTRIBUTION_TIER_NAME` on
            *context*'s wiki (checked BEFORE any write) -- or, on an
            OVERTURN, the re-file step failed AFTER the calibration signal
            was already recorded (the suspect is no longer readable, or
            :func:`athenaeum.pii.place_contact_value` itself raised). In
            that second case the message names the committed signal
            explicitly and points at the real recovery path
            (``athenaeum attribution place <suspect-id> --as ...``) rather
            than letting a retry of this same call fail opaquely -- see
            the try/except around the re-file step for why a retry cannot
            double-record the signal either way.
        ValueError: propagated from
            :func:`athenaeum.calibration.record_audit_review` for an
            unknown or already-reviewed *audit_id* (same vocabulary; the
            lookup above is what turns "unknown" and "not attribution" into
            the SAME clear error before any write happens). This is also
            exactly what a caller sees if it retries this function with an
            *audit_id* whose review already landed -- by design, never a
            duplicate write.
    """
    if context.store is None:
        raise AttributionAuditReviewError(
            "this AttributionContext has no store; there is no calibration "
            "ledger to read or write"
        )
    # The context's wiki may be a surface: its location picks the calibration
    # ledger read and written, not the default one's (athenaeum#3919).
    records = read_calibration_ledger(context.store, location=context.location)
    audit = next(
        (
            r
            for r in records
            if r.get("kind") == _CALIBRATION_AUDIT_KIND and str(r.get("id")) == audit_id
        ),
        None,
    )
    if audit is None or audit.get("tier") != ATTRIBUTION_TIER_NAME:
        raise AttributionAuditReviewError(
            f"not a pending attribution audit item: {audit_id!r}"
        )
    suspect_id = str(audit.get("proposal_id") or "")

    review = record_audit_review(
        context.store,
        location=context.location,
        audit_id=audit_id,
        human_verdict=human_verdict,
        note=note,
    )
    if not review["overturned"]:
        return AttributionAuditReviewOutcome(review=review, placement=None)

    # AC3's own ordering ("records the calibration signal, THEN re-files")
    # is fixed by design (Seer finding B, PR athenaeum#2269 -- rejected:
    # do not reorder). The ledger write above is already committed and
    # permanent by the time we reach here: `calibration.record_audit_review`
    # allows each audit item to be reviewed AT MOST ONCE (raises
    # ``ValueError`` on any second call for the same `audit_id`), so a
    # caller that retries THIS function with the same `audit_id` after a
    # failure below gets that same ``ValueError`` immediately, before
    # `place_contact_value` is ever reached again -- the calibration
    # signal is therefore idempotent by construction and CANNOT be
    # double-recorded by a retry. But a raw retry also cannot complete the
    # placement either, and a bare exception from `read_suspect` /
    # `place_contact_value` would otherwise leak out unwrapped with no
    # indication that the signal already landed or what to do next. Wrap
    # both in one `AttributionAuditReviewError` that says so explicitly
    # and names the real recovery path -- re-filing directly via
    # `athenaeum attribution place <suspect-id> --as ...`, which the
    # suspect file (untouched by this failure) still supports.
    try:
        suspect = read_suspect(
            context.private_root, suspect_id, read=suspect_value_reader(context)
        )
        if suspect is None or not suspect.value:
            raise AttributionAuditReviewError(
                f"cannot re-file overturned audit {audit_id!r}: suspect "
                f"{suspect_id!r} is no longer readable under {context.private_root}"
            )

        def _recheck(recheck_value: str, **kwargs: Any) -> AttributionVerdict:
            return check_contact_attribution(recheck_value, context=context, **kwargs)

        placement = pii.place_contact_value(
            context.contacts_place,
            suspect.value,
            verdict=human_verdict,
            target_uid=suspect.target_uid,
            target_name=suspect.target_name,
            owner_uid=owner_uid,
            owner_name=owner_name,
            alias_relation=alias_relation,
            original_source=suspect.source_ref,
            writer=WRITER_RE_ATTRIBUTION,
            # Design §8.1: a human answer carries no calibrated probability,
            # model id or prompt sha -- there was no model call to
            # attribute it to, same as `_cmd_attribution._cmd_place`'s own
            # human re-filing.
            model=None,
            prompt_sha256=None,
            calibrated_p=None,
            decided_by="human",
            observed_at=now_iso(),
            apply=True,
            recheck=_recheck,
            propose_merge=propose_merge,
            index=index,
        )
        if placement.path is not None:
            settle_suspect(context, suspect_id, placement.placed_uid)
    except AttributionAuditReviewError:
        raise
    except Exception as exc:
        raise AttributionAuditReviewError(
            f"the overturn of audit {audit_id!r} (human_verdict={human_verdict!r}) was "
            "RECORDED, but re-filing the value failed "
            f"({type(exc).__name__}: {exc}). The calibration signal is already "
            "permanent -- do not retry this function with the same audit_id, it will "
            "raise ValueError('audit item already reviewed'). Re-file the value "
            f"directly instead: `athenaeum attribution place {suspect_id} --as "
            "own|other:<uid>|alias:<relation>|merge:<uid>`."
        ) from exc
    return AttributionAuditReviewOutcome(review=review, placement=placement)


def _still_filed(context: AttributionContext, suspect_id: str) -> str:
    """Where the suspect's address is filed now, for a person to act on; else ``""``."""
    root = context.contacts_root
    try:
        suspect = read_suspect(
            context.private_root, suspect_id, read=suspect_value_reader(context)
        )
    except (SuspectIdError, pii.ExcludedSurfaceUnavailable):
        return ""  # the review stands; there is no record to name
    if suspect is None or not suspect.value:
        return ""
    index = pii.ExcludedRecordIndex(root)
    holding = index.all_by_identifier(suspect.value)
    target = index.by_uid(suspect.target_uid)
    named = [target] if target in holding else holding
    if not named:
        return ""
    return (
        f" The address is still on {', '.join(str(p) for p in named)}; no command "
        "removes a filed address, so edit that record."
    )


def review_sampled_audit(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    *,
    audit_id: str,
    human_verdict: str,
    note: str = "",
    location: str | None = None,
    reviewed_by: str = "",
    answer_file: str = "",
    names_nobody: bool = False,
) -> tuple[dict[str, Any], str]:
    """Record a review of any sampled audit item, re-filing where the tier needs it.

    The one call for ``decisions answer`` and ``calibration review``: an overturn
    in the attribution tier also re-files the contact value
    (athenaeum#4044). Returns ``(review record, follow-up)``; *follow-up* is
    empty unless the value was not re-filed, and then says what to run. The
    review is recorded either way. Raises :class:`ValueError` as
    :func:`athenaeum.calibration.record_audit_review` does.

    *reviewed_by* is set when the answerer is not a person. Its answer, confirm or
    overturn, is recorded as a recommendation under that name: no contact value
    moves, calibration does not count it and the item stays open for a person.
    *answer_file* names the answer file, so it is recorded once.

    A person's overturn raises
    :class:`~athenaeum.storage.UndeclaredVaultDataError`, before anything is
    written, where ``attribution place`` would refuse to file.
    """
    audit = next(
        (
            r
            for r in read_calibration_ledger(store, location=location)
            if r.get("kind") == _CALIBRATION_AUDIT_KIND and str(r.get("id")) == audit_id
        ),
        None,
    )

    def _record() -> dict[str, Any]:
        return record_audit_review(
            store,
            location=location,
            audit_id=audit_id,
            human_verdict=human_verdict,
            note=note,
            names_nobody=names_nobody,
        )

    attribution = audit is not None and audit.get("tier") == ATTRIBUTION_TIER_NAME
    overturn = audit is not None and human_verdict != audit.get("verdict")
    if reviewed_by and audit is not None:
        suggested = record_audit_recommendation(
            store,
            location=location,
            audit_id=audit_id,
            verdict=human_verdict,
            recommended_by=reviewed_by,
            note=note,
            answer_file=answer_file,
        )
        move = ""
        if attribution and overturn:
            move = (
                " The value was not moved. A person can re-file it with `athenaeum "
                f"attribution place {audit.get('proposal_id')} "
                "--as own|other:<uid>|alias:<relation>|merge:<uid>`."
            )
        return suggested, (
            f"recorded as a recommendation: {reviewed_by} is not a person, so the item "
            f"stays open for a person.{move}"
        )
    if audit is None or not attribution or not overturn:
        return _record(), ""
    recovery = (
        f"Re-file it with `athenaeum attribution place {audit.get('proposal_id')} "
        "--as own|other:<uid>|alias:<relation>|merge:<uid>`."
    )
    require_declared_vault_data(config, store)
    try:
        context = replace(build_attribution_context(store, config), location=location)
    except Exception as exc:  # noqa: BLE001 - the review must still be recorded
        return _record(), (
            f"the value was not re-filed ({type(exc).__name__}: {exc}). {recovery}"
        )
    try:
        outcome = record_attribution_audit_review(
            context, audit_id=audit_id, human_verdict=human_verdict, note=note
        )
    except AttributionAuditReviewError as exc:
        # The re-file failed after the ledger write.
        written = next(
            r
            for r in read_calibration_ledger(store, location=location)
            if r.get("kind") == _CALIBRATION_REVIEW_KIND and str(r.get("id")) == audit_id
        )
        return written, str(exc)
    placement = outcome.placement
    stays = _still_filed(context, str(audit.get("proposal_id") or ""))
    withheld = (pii.PLACEMENT_SKIPPED, pii.PLACEMENT_QUEUED, pii.PLACEMENT_DECLINED)
    if placement is not None and (
        placement.outcome in withheld
        # The re-check read it as non-personal; the reviewer did not say so.
        or (placement.outcome == pii.PLACEMENT_LOGGED and human_verdict != "non-personal")
    ):
        return outcome.review, (
            f"the value was not re-filed ({placement.detail}). {recovery}{stays}"
        )
    if human_verdict in (JUDGEMENT_OTHER_UNKNOWN, JUDGEMENT_NON_PERSONAL) and stays:
        return outcome.review, f"nothing was filed for {human_verdict!r}.{stays}"
    return outcome.review, ""


# ---------------------------------------------------------------------------
# Observe-mode pipeline hook (design §9.1, §9.2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ShadowEscalationSummary:
    """What one :func:`escalate_shadow_suspects` sweep saw (design §9.2).

    ``proposed`` counts placements the apply path WOULD have made
    (:data:`athenaeum.pii.PLACEMENT_PROPOSED`); ``queued`` counts suspects
    that would reach a human. ``placements`` and ``queue_items`` carry the
    objects themselves so an L4 caller can act on them -- in this issue it
    only counts and logs them, because observe mode files nothing.

    **The four skip/do counters partition ``considered`` exactly** (issue
    athenaeum#2212)::

        considered == escalated
                      + skipped_not_suspect
                      + skipped_already_answered
                      + skipped_over_cap

    so an operator can reconcile the row rather than infer a remainder.
    ``skipped_over_cap`` counts only suspects that still NEED escalating and
    did not fit the cap, which is the number that must drain to zero as
    successive sweeps work through a backlog.

    ``memo_hits`` is kept and still counts honestly, but is normally ``0``
    in a sweep now: a memo hit is exactly what ``skipped_already_answered``
    filters out BEFORE the cap is spent on it, so the sweep rarely reaches
    one. It is ``skipped_already_answered`` that carries the "this cost no
    model call" story for this function; ``memo_hits`` still moves for the
    direct :func:`escalate_contact_attribution_suspect` callers.
    """

    considered: int = 0
    escalated: int = 0
    proposed: int = 0
    queued: int = 0
    memo_hits: int = 0
    skipped_not_suspect: int = 0
    skipped_already_answered: int = 0
    skipped_over_cap: int = 0
    placements: tuple["pii.ContactPlacement", ...] = ()
    queue_items: tuple[EscalationItem, ...] = ()
    outcomes: tuple[EscalationOutcome, ...] = ()


def escalate_shadow_suspects(
    context: AttributionContext,
    *,
    client: "LLMBackend | None" = None,
    config: dict[str, Any] | None = None,
    usage: TokenUsage | None = None,
    limit: int | None = None,
) -> ShadowEscalationSummary:
    """Escalate the parked SHADOW suspects, filing nothing (design §9.1).

    The observe-mode pipeline hook. Every suspect is escalated with
    ``apply=False``, so each placement comes back as
    :data:`athenaeum.pii.PLACEMENT_PROPOSED` and the proposed placement plus
    its calibrated probability is written to the attribution log
    (:func:`log_attribution_escalation`) -- design §9.2's "shadow escalation
    verdicts and their calibrated probabilities". **No contact record is
    written and no writer's output changes.**

    Costs nothing without a client: ``client=None`` returns an empty summary
    before reading the suspects directory at all. A clientless escalation
    would yield ``unclear`` for every suspect (design §6.3) and so flood the
    human queue on every run -- the one failure mode a default-on observe
    hook could cause. This is the second of the two guards; the first is
    ``librarian.attribution.escalate``, which is DEFAULT OFF
    (:func:`athenaeum.attribution_settings.resolve_attribution_escalate`).

    *limit* caps how many suspects one sweep escalates
    (``librarian.attribution.max_escalations_per_run``, default 25, when the
    caller resolves it). ``None`` means uncapped, and a non-positive value
    means "do nothing" -- the same escape hatch the librarian's own runtime
    knob uses. Suspects are taken in sorted filename order, which is stable
    across runs, so a capped sweep works through a backlog deterministically
    rather than re-rolling the same arbitrary subset.

    **The cap is applied to what still needs escalating, not to the whole
    directory** (issue athenaeum#2212). Sorted order alone is only half of
    "works through a backlog": slicing the full listing re-selects the same
    first *limit* entries on every run, so with a backlog larger than the
    cap the tail is never reached and ``skipped_over_cap`` never drains. The
    memo made the repeat calls free, which is why the stall was silent --
    it is a progress bug, not a spend bug. So two classes are filtered out
    BEFORE the slice, keeping sorted order among what remains:

    - a suspect whose question has already been answered under the CURRENT
      ``(model, prompt_sha256)`` identity, i.e. one the memo already holds a
      row for. The memo -- not the suspect file's ``judgement`` stamp -- is
      the oracle here, deliberately: it is keyed on exactly the five
      components that decide whether a fresh call would ask a NEW question
      (design §4.3), so a bumped model or an edited judge prompt still
      re-asks (the property :func:`attribution_memo_key` exists for), and a
      fail-closed ``unclear`` -- which athenaeum#2212 stopped memoising --
      correctly stays pending so the retry the design promises can happen.
      A ``judgement``-stamp filter would silently defeat both.
    - a suspect whose ``disposition`` is not ``suspect``.
      :func:`escalate_contact_attribution_suspect` returns ``escalated=
      False`` for those without a model call (design §6.1), so letting one
      consume cap budget costs a slot and buys nothing.

    The memo is read ONCE per sweep rather than per suspect. A row appended
    by this sweep's own escalations is therefore not in that snapshot, which
    is harmless: those suspects were selected precisely because no row
    existed, and the next sweep reads a fresh snapshot.
    """
    if client is None:
        return ShadowEscalationSummary()
    if limit is not None and limit <= 0:
        return ShadowEscalationSummary()
    suspects = iter_parked_suspects(
        context.private_root, shadow_only=True, read=suspect_value_reader(context)
    )
    return _escalate_parked_suspects(
        context, suspects, apply=False, client=client, config=config, usage=usage, limit=limit
    )


def escalate_enforced_suspects(
    context: AttributionContext,
    *,
    client: "LLMBackend | None" = None,
    config: dict[str, Any] | None = None,
    usage: TokenUsage | None = None,
    limit: int | None = None,
) -> ShadowEscalationSummary:
    """Escalate withheld (non-shadow) SUSPECT suspects, filing for real (issue athenaeum#2220).

    The enforce-mode counterpart to :func:`escalate_shadow_suspects`. A
    writer withholds a suspect value from its target exactly when
    :func:`should_enforce_verdict` says so (D1-narrow, or an enforced
    question class), parking it NON-shadow. That withheld value is already
    not on its target -- resolving it for real, by placing it on the
    model's answer or sending it to a human when the model cannot settle
    it, is the whole point of enforce mode (design §9.1). D1-narrow's own
    non-shadow entries are filtered out by *disposition* alone, the same
    way :func:`escalate_shadow_suspects` already filters a non-``suspect``
    entry: D1-narrow's disposition is :data:`DISPOSITION_NON_PERSONAL`,
    never :data:`DISPOSITION_SUSPECT`, so it carries no question to ask and
    this sweep is a correct no-op for it, by construction, without a
    special case.

    Mirrors :func:`escalate_shadow_suspects`'s memo/cap/ordering discipline
    exactly (see its docstring), with two differences: it reads NON-shadow
    suspects instead of shadow ones, and it passes ``apply=True`` to
    :func:`escalate_contact_attribution_suspect`, so an at-or-above-
    threshold placement actually writes (design §9.1's "escalation places
    what it can") instead of only logging what it would have placed.
    """
    if client is None:
        return ShadowEscalationSummary()
    if limit is not None and limit <= 0:
        return ShadowEscalationSummary()
    suspects = [
        s
        for s in iter_parked_suspects(
            context.private_root, shadow_only=False, read=suspect_value_reader(context)
        )
        if not s.shadow and s.disposition == DISPOSITION_SUSPECT
    ]
    return _escalate_parked_suspects(
        context, suspects, apply=True, client=client, config=config, usage=usage, limit=limit
    )


def _escalate_parked_suspects(
    context: AttributionContext,
    suspects: list[ParkedSuspect],
    *,
    apply: bool,
    client: "LLMBackend | None",
    config: dict[str, Any] | None,
    usage: TokenUsage | None,
    limit: int | None,
) -> ShadowEscalationSummary:
    """Shared body of :func:`escalate_shadow_suspects` /
    :func:`escalate_enforced_suspects` — *suspects* is already the right
    population (shadow-only or withheld-only); only *apply* differs between
    the two callers. Split out so the memo/cap/ordering discipline
    documented on :func:`escalate_shadow_suspects` is written once, and so
    an edit to it cannot silently diverge between the two modes.
    """
    suspects = [s for s in suspects if s.value]  # nothing is asked about a value that is gone
    # A question names everybody it is about, so there is none about a private page. The
    # suspect stays, and `athenaeum attribution show` shows it to the owner.
    from athenaeum.intake_destination import page_is_private

    known: dict[str, bool] = {}

    def about_a_private_page(suspect: ParkedSuspect) -> bool:
        named = {suspect.target_uid, suspect.merged_into, *suspect.candidates}
        named.update(_holder_uids(context, suspect.value))
        for uid in sorted(named):
            if uid not in known:
                known[uid] = page_is_private(
                    context.store, config, uid, context.entity_index, location=context.location
                )
        return any(known[uid] for uid in named)

    asked = [s for s in suspects if not about_a_private_page(s)]
    if len(asked) != len(suspects):
        log.info(
            "attribution: %d suspect(s) are about a private page, so no question is asked. "
            "Their files are in _attribution/suspects of the private location; `athenaeum "
            "attribution show <file name without .md>` shows one",
            len(suspects) - len(asked),
        )
    suspects = asked
    considered = len(suspects)
    memo = read_attribution_memo(
        default_attribution_memo_path(context.private_root)
    )
    pending: list[ParkedSuspect] = []
    skipped_not_suspect = 0
    skipped_already_answered = 0
    for suspect in suspects:
        parked_verdict = verdict_from_parked_suspect(suspect)
        if parked_verdict.disposition != DISPOSITION_SUSPECT:
            skipped_not_suspect += 1
            continue
        model, prompt_sha256 = attribution_call_identity(
            question_class_for(parked_verdict.checks), config
        )
        if (
            attribution_memo_key(
                value_key=suspect.value_key,
                target_uid=suspect.target_uid,
                source_ref=suspect.source_ref,
                prompt_sha256=prompt_sha256,
                model=model,
            )
            in memo
        ):
            skipped_already_answered += 1
            continue
        pending.append(suspect)
    selected = pending if limit is None else pending[:limit]
    escalated = 0
    proposed = 0
    queued = 0
    memo_hits = 0
    placements: list["pii.ContactPlacement"] = []
    queue_items: list[EscalationItem] = []
    outcomes: list[EscalationOutcome] = []
    for suspect in selected:
        outcome = escalate_contact_attribution_suspect(
            context,
            suspect.value,
            verdict_from_parked_suspect(suspect),
            target_uid=suspect.target_uid,
            target_name=suspect.target_name,
            target_type=None,
            source_ref=suspect.source_ref,
            writer=suspect.writer or WRITER_RE_ATTRIBUTION,
            client=client,
            config=config,
            usage=usage,
            apply=apply,
            suspect_id=suspect.suspect_id,
        )
        outcomes.append(outcome)
        if not outcome.escalated:
            continue
        escalated += 1
        if outcome.memo_hit:
            memo_hits += 1
        if outcome.placement is not None:
            placements.append(outcome.placement)
            if outcome.placement.outcome == pii.PLACEMENT_PROPOSED:
                proposed += 1
        if outcome.queue_items:
            queued += 1
            queue_items.extend(outcome.queue_items)
    return ShadowEscalationSummary(
        considered=considered,
        escalated=escalated,
        proposed=proposed,
        queued=queued,
        memo_hits=memo_hits,
        skipped_not_suspect=skipped_not_suspect,
        skipped_already_answered=skipped_already_answered,
        skipped_over_cap=max(0, len(pending) - len(selected)),
        placements=tuple(placements),
        queue_items=tuple(queue_items),
        outcomes=tuple(outcomes),
    )


__all__ += [
    "calibrated_probability",
    "calibrated_probability_for_class",
    "threshold_for_class",
    "attribution_call_identity",
    "ATTRIBUTION_MEMO_FILENAME",
    "ATTRIBUTION_MEMO_VERSION",
    "ATTRIBUTION_LOG_KIND_ESCALATION",
    "default_attribution_memo_path",
    "attribution_memo_key",
    "read_attribution_memo",
    "memo_lookup",
    "record_attribution_memo",
    "is_memoisable_judgement",
    "SuspectIdError",
    "ParkedSuspect",
    "suspect_id_for",
    "suspect_path_for_id",
    "read_suspect",
    "iter_parked_suspects",
    "verdict_from_parked_suspect",
    "record_suspect_judgement",
    "log_attribution_escalation",
    "AttributionMergeProposal",
    "EscalationOutcome",
    "build_attribution_question",
    "escalate_contact_attribution_suspect",
    "AttributionAuditReviewError",
    "AttributionAuditReviewOutcome",
    "record_attribution_audit_review",
    "review_sampled_audit",
    "ShadowEscalationSummary",
    "escalate_shadow_suspects",
    "escalate_enforced_suspects",
]


# ---------------------------------------------------------------------------
# The persisted observe report (design §9.2/§9.3, issue athenaeum#2218)
# ---------------------------------------------------------------------------
#
# `athenaeum contact-surface-lint --attribution` (:mod:`athenaeum.
# contact_surface_lint`) writes one of these every time it runs. It is the
# record design §9.3 calls "an observe report": "the record
# `contact-surface-lint --attribution` persists on the excluded surface:
# per-class shadow counts and the model and prompt sha it ran under, never a
# value." athenaeum#2220's `auto` preflight reads this ledger to decide
# whether a class has an operator-acknowledged clean observe report before
# it will enforce for that class (§9.1, §9.3) -- so this shape is a
# contract for that sibling issue, not merely this one's own output.
#
# Deliberately the SAME shape (append-only JSONL, one row per record,
# ``v``-versioned, a `default_*_path` beside the log/memo) as
# :func:`athenaeum.pii.append_observation` / :func:`append_attribution_memo`
# above -- a third ledger on this surface following a fourth convention
# would cost a reader nothing except having to notice it is different for
# no reason.

#: Observe-report ledger filename, on the contacts (excluded) surface beside
#: the attribution log and the memo (design §4.3's sibling files).
ATTRIBUTION_OBSERVE_REPORT_FILENAME = "_attribution_observe_reports.jsonl"

#: Row-schema version, mirroring :data:`ATTRIBUTION_LOG_VERSION`.
ATTRIBUTION_OBSERVE_REPORT_VERSION = 1


def default_attribution_observe_report_path(contacts_root: Path) -> Path:
    """Default observe-report ledger path:
    ``<contacts_root>/_attribution_observe_reports.jsonl``."""
    return Path(contacts_root) / ATTRIBUTION_OBSERVE_REPORT_FILENAME


@dataclass(frozen=True)
class ObserveReport:
    """One persisted observe report (design §9.3).

    ``per_class_shadow_counts`` is ``{question_class: suspect_count}`` from
    the sweep that produced this report -- "shadow" because every suspect an
    observe-mode writer parks is a shadow entry (design §9.1), and this
    report summarises exactly that population for the run it covers.
    ``model_by_class`` / ``prompt_sha256_by_class`` are
    ``{question_class: value}``, the ``(model, prompt_sha256)`` pair
    :func:`attribution_call_identity` resolved for that class AT REPORT TIME
    -- "the model and prompt sha in effect" (design §9.3), independent of
    whether any suspect in that class was actually escalated this run. Never
    a value, by construction: every field here is a count, an id, or a model
    name.
    """

    report_id: str
    ts: str
    per_class_shadow_counts: dict[str, int] = field(default_factory=dict)
    model_by_class: dict[str, str] = field(default_factory=dict)
    prompt_sha256_by_class: dict[str, str] = field(default_factory=dict)


def build_attribution_observe_report_record(
    *,
    report_id: str,
    ts: str,
    per_class_shadow_counts: dict[str, int],
    model_by_class: dict[str, str],
    prompt_sha256_by_class: dict[str, str],
) -> dict[str, Any]:
    """Build one observe-report record dict (the on-disk JSONL shape)."""
    return {
        "v": ATTRIBUTION_OBSERVE_REPORT_VERSION,
        "report_id": report_id,
        "ts": ts,
        "per_class_shadow_counts": dict(per_class_shadow_counts),
        "model_by_class": dict(model_by_class),
        "prompt_sha256_by_class": dict(prompt_sha256_by_class),
    }


def append_attribution_observe_report(
    contacts_root: Path,
    *,
    per_class_shadow_counts: dict[str, int],
    model_by_class: dict[str, str],
    prompt_sha256_by_class: dict[str, str],
    report_id: str | None = None,
    ts: str | None = None,
    log_path: Path | None = None,
) -> ObserveReport:
    """Append one observe report. Raises on a write failure (not best-effort).

    Mirrors :func:`athenaeum.pii.append_observation`'s discipline: the append
    IS the entire side effect, so a failure surfaces to the caller rather
    than being silently dropped. *report_id* defaults to a fresh
    :func:`uuid.uuid4` hex string when not given; *ts* defaults to
    :func:`athenaeum.clock.now_iso`.
    """
    rid = report_id if report_id is not None else uuid.uuid4().hex
    timestamp = ts if ts is not None else now_iso()
    record = build_attribution_observe_report_record(
        report_id=rid,
        ts=timestamp,
        per_class_shadow_counts=per_class_shadow_counts,
        model_by_class=model_by_class,
        prompt_sha256_by_class=prompt_sha256_by_class,
    )
    target = (
        log_path
        if log_path is not None
        else default_attribution_observe_report_path(contacts_root)
    )
    _append_row(target, record)
    return ObserveReport(
        report_id=rid,
        ts=timestamp,
        per_class_shadow_counts=dict(per_class_shadow_counts),
        model_by_class=dict(model_by_class),
        prompt_sha256_by_class=dict(prompt_sha256_by_class),
    )


def read_attribution_observe_reports(contacts_root: Path) -> list[ObserveReport]:
    """Read every well-formed observe-report row at the default path.

    Tolerant, mirroring :func:`read_attribution_memo`: an unreadable file or
    a malformed line is skipped (logged at WARNING), never fatal -- a ledger
    reader degrades to "no reports yet", not a crash. Returns reports in file
    order (oldest first).
    """
    path = default_attribution_observe_report_path(contacts_root)
    try:
        text = _read_text_at(path)
    except _READ_ERRORS:
        return []
    if text is None:
        return []
    reports: list[ObserveReport] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            raw = json.loads(stripped)
        except json.JSONDecodeError:
            log.warning(
                "pii_attribution: skipping malformed observe-report line %d in %s",
                lineno,
                path,
            )
            continue
        if not isinstance(raw, dict) or not raw.get("report_id"):
            log.warning(
                "pii_attribution: skipping keyless observe-report line %d in %s",
                lineno,
                path,
            )
            continue
        reports.append(
            ObserveReport(
                report_id=str(raw["report_id"]),
                ts=str(raw.get("ts", "")),
                per_class_shadow_counts={
                    str(k): int(v)
                    for k, v in (raw.get("per_class_shadow_counts") or {}).items()
                    if isinstance(v, int | float)
                },
                model_by_class={
                    str(k): str(v)
                    for k, v in (raw.get("model_by_class") or {}).items()
                },
                prompt_sha256_by_class={
                    str(k): str(v)
                    for k, v in (raw.get("prompt_sha256_by_class") or {}).items()
                },
            )
        )
    return reports


# ---------------------------------------------------------------------------
# Observe-report acknowledgement (design §9.3, issue athenaeum#2220)
# ---------------------------------------------------------------------------
#
# "The operator acknowledges a report as clean with `athenaeum attribution
# ack-observe-report <report-id>`. An acknowledgement is valid for a class
# when the report covers that class under the same model and prompt sha the
# class resolves to now." (design §9.3) -- the ack itself names only a
# report id; which classes/model/prompt it covers is read back OFF THAT
# REPORT (:class:`ObserveReport`'s own ``model_by_class`` /
# ``prompt_sha256_by_class``, which already cover every question class —
# see :func:`athenaeum.contact_surface_lint.persist_observe_report`), never
# duplicated onto the ack. That is what makes "a changed model or prompt
# makes the acknowledgement stale" (design §9.3) automatic: the ack does not
# move, but the LIVE (model, prompt_sha256) a class resolves to
# (:func:`attribution_call_identity`) no longer matches what the acknowledged
# report recorded, so :func:`attribution_class_observe_report_acknowledged`
# stops finding a match for that class without anyone editing the ack.
#
# Same append-only JSONL convention as the observe-report ledger itself
# (and :func:`athenaeum.pii.append_observation` before it) -- a fourth
# ledger shape here would cost a reader nothing except having to notice it
# differs for no reason.

#: Ack ledger filename, beside the observe-report ledger on the contacts
#: (excluded) surface.
ATTRIBUTION_OBSERVE_REPORT_ACK_FILENAME = "_attribution_observe_report_acks.jsonl"

#: Row-schema version, mirroring :data:`ATTRIBUTION_OBSERVE_REPORT_VERSION`.
ATTRIBUTION_OBSERVE_REPORT_ACK_VERSION = 1


def default_attribution_observe_report_ack_path(contacts_root: Path) -> Path:
    """Default ack-ledger path: ``<contacts_root>/_attribution_observe_report_acks.jsonl``."""
    return Path(contacts_root) / ATTRIBUTION_OBSERVE_REPORT_ACK_FILENAME


@dataclass(frozen=True)
class ObserveReportAck:
    """One operator acknowledgement of an observe report (design §9.3).

    Carries only the report id acknowledged, a fresh ack id, and a
    timestamp — never a value, a model or a prompt sha. Those live on the
    :class:`ObserveReport` the ack points at, read back at check time so a
    later model/prompt change can make the SAME ack stale without rewriting
    it (see this section's module comment above).
    """

    ack_id: str
    report_id: str
    ts: str


def build_attribution_observe_report_ack_record(
    *, ack_id: str, report_id: str, ts: str
) -> dict[str, Any]:
    """Build one ack record dict (the on-disk JSONL shape)."""
    return {
        "v": ATTRIBUTION_OBSERVE_REPORT_ACK_VERSION,
        "ack_id": ack_id,
        "report_id": report_id,
        "ts": ts,
    }


class ObserveReportAckError(ValueError):
    """Raised by :func:`acknowledge_attribution_observe_report` on an unknown report id.

    An acknowledgement of a report that was never persisted would silently
    create a dangling ack that can never match a live report — loud, rather
    than a no-op the operator would have no way to notice (issue
    athenaeum#2220).
    """


def append_attribution_observe_report_ack(
    contacts_root: Path,
    *,
    report_id: str,
    ack_id: str | None = None,
    ts: str | None = None,
    log_path: Path | None = None,
) -> ObserveReportAck:
    """Append one observe-report acknowledgement. Raises on a write failure.

    Mirrors :func:`append_attribution_observe_report`'s discipline exactly:
    the append IS the entire side effect. *ack_id* defaults to a fresh
    :func:`uuid.uuid4` hex string; *ts* defaults to
    :func:`athenaeum.clock.now_iso`. Does not itself check that *report_id*
    names a real report — see :func:`acknowledge_attribution_observe_report`
    for the validated, CLI-facing entry point; this primitive is the raw
    append, for callers (such as a test fixture) that already know the id
    is good.
    """
    aid = ack_id if ack_id is not None else uuid.uuid4().hex
    timestamp = ts if ts is not None else now_iso()
    record = build_attribution_observe_report_ack_record(
        ack_id=aid, report_id=report_id, ts=timestamp
    )
    target = (
        log_path
        if log_path is not None
        else default_attribution_observe_report_ack_path(contacts_root)
    )
    _append_row(target, record)
    return ObserveReportAck(ack_id=aid, report_id=report_id, ts=timestamp)


def read_attribution_observe_report_acks(contacts_root: Path) -> list[ObserveReportAck]:
    """Read every well-formed ack row at the default path.

    Tolerant, mirroring :func:`read_attribution_observe_reports`: an
    unreadable file or a malformed line is skipped (logged at WARNING),
    never fatal. Returns acks in file order (oldest first).
    """
    path = default_attribution_observe_report_ack_path(contacts_root)
    try:
        text = _read_text_at(path)
    except _READ_ERRORS:
        return []
    if text is None:
        return []
    acks: list[ObserveReportAck] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            raw = json.loads(stripped)
        except json.JSONDecodeError:
            log.warning(
                "pii_attribution: skipping malformed observe-report-ack line %d in %s",
                lineno,
                path,
            )
            continue
        if not isinstance(raw, dict) or not raw.get("ack_id") or not raw.get("report_id"):
            log.warning(
                "pii_attribution: skipping keyless observe-report-ack line %d in %s",
                lineno,
                path,
            )
            continue
        acks.append(
            ObserveReportAck(
                ack_id=str(raw["ack_id"]),
                report_id=str(raw["report_id"]),
                ts=str(raw.get("ts", "")),
            )
        )
    return acks


def acknowledge_attribution_observe_report(
    contacts_root: Path, report_id: str
) -> ObserveReportAck:
    """Validate *report_id* names a real persisted report, then acknowledge it.

    Raises :class:`ObserveReportAckError` when *report_id* matches no row in
    :func:`read_attribution_observe_reports` — the CLI-facing entry point
    (``athenaeum attribution ack-observe-report``) must not let an operator
    acknowledge a report id that was never written, which would otherwise
    look like a successful acknowledgement forever.
    """
    reports = read_attribution_observe_reports(contacts_root)
    if not any(r.report_id == report_id for r in reports):
        raise ObserveReportAckError(
            f"no observe report with id {report_id!r} under {contacts_root} "
            "(run `athenaeum contact-surface-lint --attribution` first)"
        )
    return append_attribution_observe_report_ack(contacts_root, report_id=report_id)


def attribution_class_observe_report_acknowledged(
    contacts_root: Path,
    question_class: str,
    config: dict[str, Any] | None,
) -> bool:
    """True when an acknowledged, non-stale observe report covers *question_class*.

    Design §9.3: "An acknowledgement is valid for a class when the report
    covers that class under the same model and prompt sha the class
    resolves to now." Walks every ack, resolves the report it points at,
    and compares that report's ``model_by_class``/``prompt_sha256_by_class``
    entries for *question_class* against :func:`attribution_call_identity`'s
    LIVE answer for the same class — a changed model or judge prompt since
    the report ran makes every ack that cites it stale for this class,
    automatically, with nothing to edit on the ack itself.
    """
    model, prompt_sha256 = attribution_call_identity(question_class, config)
    acks = read_attribution_observe_report_acks(contacts_root)
    if not acks:
        return False
    reports_by_id = {r.report_id: r for r in read_attribution_observe_reports(contacts_root)}
    for ack in acks:
        report = reports_by_id.get(ack.report_id)
        if report is None:
            continue
        if (
            report.model_by_class.get(question_class) == model
            and report.prompt_sha256_by_class.get(question_class) == prompt_sha256
        ):
            return True
    return False


def attribution_class_has_valid_calibration(
    question_class: str, config: dict[str, Any] | None
) -> bool:
    """True when *question_class* has a calibration record valid for enforcement.

    Design §9.3: "its ``model`` equals the model that class resolves to; its
    ``prompt_sha256`` equals the live prompt's; it passes the bar in
    §12.3." :func:`_valid_calibration_entry` already checks the third
    condition (``passes``); this adds the first two, comparing the entry's
    stored ``model``/``prompt_sha256`` against
    :func:`attribution_call_identity`'s live answer for this class. Stricter
    than :func:`_valid_calibration_entry` alone (which
    :func:`threshold_for_class` / :func:`calibrated_probability_for_class`
    use unchanged for their own, pre-existing purposes) — this function is
    the ``auto`` preflight's own check, not a replacement for those.
    """
    entry = _valid_calibration_entry(question_class)
    if entry is None:
        return False
    model, prompt_sha256 = attribution_call_identity(question_class, config)
    return entry.model == model and entry.prompt_sha256 == prompt_sha256


#: Memoizes :func:`attribution_enforced_classes`'s ``auto``-mode preflight
#: for one run (issue athenaeum#2220, Seer PR review finding on PR
#: athenaeum#2348). Without this, the function's own docstring claim --
#: "called once ... so every writer in one run sees the same decision and
#: a demoted class logs its WARNING exactly once per run" -- was false:
#: :func:`build_attribution_context` called it UNCONDITIONALLY on every
#: build, and several real callers build a fresh context once per raw
#: file/record inside a run-length loop
#: (``tier0_marks.record_correspondent_contact``, the tier-3 scrub wiring
#: in ``librarian.py``, ``corrections.py``'s batch-file path), so a
#: multi-file run re-read the calibration YAML and both observe-report
#: ledgers for all five classes, and re-logged up to five WARNINGs, once
#: PER FILE rather than once per run.
#:
#: Keyed on the caller's :class:`~athenaeum.pii.ExcludedRecordIndex`
#: object IDENTITY -- the exact precedent :data:`_CHILD_C_INDEX_CACHE`
#: already sets for :func:`_cached_child_c_indexes`, reused rather than
#: reinvented. ``excluded_index`` is the right handle for THIS cache
#: specifically because, unlike ``entity_index`` (``None`` whenever no
#: wiki directory exists yet), :func:`build_attribution_context` NEVER
#: leaves it unset: it resolves one on every call, built fresh or passed
#: in. Every run-length loop that builds one context per file already
#: builds ONE ``ExcludedRecordIndex`` ahead of the loop and threads it
#: through for an unrelated reason (issue athenaeum#883: avoiding an
#: O(corpus) rescan per file) -- this piggybacks on that SAME object
#: rather than asking any caller to plumb a new one through. A caller that
#: builds a fresh index per call (no loop to share one over) simply never
#: hits the cache, exactly like :func:`_cached_child_c_indexes`'s own
#: documented degrade path: never worse than the pre-cache cost, only
#: sometimes not better.
#:
#: The stored ``(mode, contacts_root)`` pair is the staleness guard,
#: mirroring the stored secret in :data:`_CHILD_C_INDEX_CACHE`: if either
#: differs from what THIS call resolves, the entry is a miss, never a
#: stale hit -- a config change under a reused index object must never
#: return a different call's answer. A mid-run change to the CONTENT of
#: the calibration file or the observe-report ledger is deliberately NOT
#: detected: the whole point of a run-start preflight is "decide once,
#: use for the whole run" (design §9.3's "checks both at run start"), so a
#: ledger append mid-run -- e.g. this same run's own lint pass
#: acknowledging a report -- must not retroactively change what an
#: earlier-built context in this run already decided.
#:
#: A :class:`weakref.WeakKeyDictionary`, not a plain module-level dict, so
#: this never pins an ``ExcludedRecordIndex`` the rest of the process has
#: already let go of, and -- just as important for the test suite, which
#: builds many contexts over many independent ``tmp_path`` roots -- never
#: leaks a cached answer across two unrelated index objects: once an
#: index is garbage-collected, its entry goes with it, so there is no
#: process-global state for one test's cache to leave behind for the next.
_ATTRIBUTION_ENFORCED_CLASSES_CACHE: (
    "weakref.WeakKeyDictionary[pii.ExcludedRecordIndex, tuple[str, Path, frozenset[str]]]"
) = weakref.WeakKeyDictionary()


_PASS_ENFORCED: "ContextVar[dict[tuple[str, str], frozenset[str]] | None]" = ContextVar(
    "athenaeum_attribution_pass_classes", default=None
)


@contextmanager
def deciding_enforced_classes_once() -> Iterator[None]:
    """Evaluate which question classes enforce once for the whole block.

    The answer depends on configuration and the calibration files only, and a
    pass rebuilds its context after its own writes (athenaeum#4164).
    """
    token = _PASS_ENFORCED.set({})
    try:
        yield
    finally:
        _PASS_ENFORCED.reset(token)


def attribution_enforced_classes(
    config: dict[str, Any] | None,
    contacts_root: Path,
    *,
    excluded_index: "pii.ExcludedRecordIndex | None" = None,
) -> frozenset[str]:
    """Which :data:`QUESTION_CLASSES` enforce, under the resolved attribution mode.

    The run-start preflight (design §9.1/§9.3, issue athenaeum#2220),
    intended to run once per run so every writer sharing one run sees the
    same decision and a demoted class logs its WARNING exactly once per
    run:

    - ``"observe"`` -- no class enforces. Cheap (no file I/O); never cached.
    - ``"enforce"`` -- every class enforces. Cheap; never cached.
    - ``"auto"`` (the default) -- a class enforces only when BOTH
      :func:`attribution_class_has_valid_calibration` and
      :func:`attribution_class_observe_report_acknowledged` hold for it;
      otherwise it observes, and this logs one WARNING naming which of the
      two checks failed. A fresh install (no valid record, no acknowledged
      report) therefore observes every class.

    **Caching (issue athenaeum#2220 fix, see
    :data:`_ATTRIBUTION_ENFORCED_CLASSES_CACHE`).** The ``auto`` branch's
    result is memoized per *excluded_index* identity when the caller
    passes one -- which :func:`build_attribution_context` always does,
    with the :class:`~athenaeum.pii.ExcludedRecordIndex` it resolves for
    its own :attr:`AttributionContext.excluded_index`. This is "once per
    run" for exactly the calls that matter: every caller that builds one
    context per raw file/record inside a run-length loop already shares
    ONE index object across that whole loop (issue athenaeum#883), so the
    expensive read and the WARNING genuinely fire once per run for those
    call sites, not once per file. A caller with no stable index to share
    (one built fresh per call, no run-length loop around it) gets no
    caching here, matching :func:`_cached_child_c_indexes`'s own
    documented limit -- never worse than before this fix, only sometimes
    not better.
    """
    mode = attribution_settings.resolve_attribution_mode(config)
    if mode == "observe":
        return frozenset()
    if mode == "enforce":
        return frozenset(QUESTION_CLASSES)
    resolved_contacts_root = Path(contacts_root)
    pass_memo = _PASS_ENFORCED.get()
    pass_key = (mode, str(resolved_contacts_root))
    if pass_memo is not None and pass_key in pass_memo:
        return pass_memo[pass_key]
    if excluded_index is not None:
        cached = _ATTRIBUTION_ENFORCED_CLASSES_CACHE.get(excluded_index)
        if cached is not None:
            cached_mode, cached_root, cached_result = cached
            if cached_mode == mode and cached_root == resolved_contacts_root:
                return cached_result
    enforced: set[str] = set()
    for question_class in QUESTION_CLASSES:
        calibration_ok = attribution_class_has_valid_calibration(question_class, config)
        ack_ok = attribution_class_observe_report_acknowledged(
            resolved_contacts_root, question_class, config
        )
        if calibration_ok and ack_ok:
            enforced.add(question_class)
        else:
            log.warning(
                "pii_attribution: auto mode observing question class %r "
                "(calibration_valid=%s, observe_report_acknowledged=%s)",
                question_class,
                calibration_ok,
                ack_ok,
            )
    result = frozenset(enforced)
    if pass_memo is not None:
        pass_memo[pass_key] = result
    if excluded_index is not None:
        _ATTRIBUTION_ENFORCED_CLASSES_CACHE[excluded_index] = (
            mode,
            resolved_contacts_root,
            result,
        )
    return result


__all__ += [
    "resolve_source_value_presence",
    "WRITER_LINT",
    "ATTRIBUTION_OBSERVE_REPORT_FILENAME",
    "ATTRIBUTION_OBSERVE_REPORT_VERSION",
    "default_attribution_observe_report_path",
    "ObserveReport",
    "build_attribution_observe_report_record",
    "append_attribution_observe_report",
    "read_attribution_observe_reports",
    "ATTRIBUTION_OBSERVE_REPORT_ACK_FILENAME",
    "ATTRIBUTION_OBSERVE_REPORT_ACK_VERSION",
    "default_attribution_observe_report_ack_path",
    "ObserveReportAck",
    "build_attribution_observe_report_ack_record",
    "ObserveReportAckError",
    "append_attribution_observe_report_ack",
    "read_attribution_observe_report_acks",
    "acknowledge_attribution_observe_report",
    "attribution_class_observe_report_acknowledged",
    "attribution_class_has_valid_calibration",
    "attribution_enforced_classes",
]
