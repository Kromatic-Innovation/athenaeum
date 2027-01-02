# SPDX-License-Identifier: Apache-2.0
"""The artifact registry: every store artifact and every machine-local kind, declared once.

Storage epic athenaeum#3221, issue athenaeum#3240. The lint, the local face and the
migration (athenaeum#3227) decide mechanically what is store content from this one
list. It supersedes the catalogue that used to live in :mod:`athenaeum.storage.filestore`;
``athenaeum.storage.ARTIFACT_REGISTRY`` is this tuple, re-exported, and every field the old
:class:`ArtifactDeclaration` carried (``name``, ``persistence_class``,
``operational_scope``, ``location``, ``source_ref``, ``file_names``) is unchanged.

**The rule.** Store content is information about the knowledge base that cannot be
recomputed from other store content. Machine-local state, derived data, logs, temp
files, exports and package data are local. A row's ``face`` says which:

* ``store`` rows name a ``namespace`` (``pages``, ``queue``, ``ledgers``, ``state``,
  ``config``, ``quarantine``, ``raw``) of a location.
* ``local`` rows name a ``kind`` of :mod:`athenaeum.storage.local`, or, when no kind
  covers the file yet, say why in ``kind_pending``. The ``config`` kind
  (``athenaeum.yaml`` at a store root) is the one kind that lives inside a store; its
  row is a store row that also names the kind.

**Source of truth.** Three things describe an artifact and none is copied into
another:

* the *namespace* of a store path is decided by
  :data:`athenaeum.storage.backends.files.KNOWLEDGE_ROOT_LAYOUT` (``wiki_class`` and
  the root mounts). A row's ``namespace`` is a claim the test
  ``tests/storage/test_registry_complete.py`` checks against the layout's own
  classifier for the row's store path (``target_path`` when it has one);
* the *kind catalog* of :mod:`athenaeum.storage.local` decides the path and private
  flag of a local file. A row's ``kind``, ``path`` and ``private`` are checked against
  the registered kind, and every registered kind must have a row;
* this registry decides which artifacts exist and what they are (class, scope,
  face, free-text and hand-edited flags, where they are today and where they go),
  and the same test checks that every file or directory name constant in
  ``src/athenaeum`` is in a row or in the explicit out-of-scope list there.

**Current and target location.** ``anchor`` and ``path`` are where the artifact is
today (``anchor`` is one of :data:`ANCHORS`; ``path`` is relative to it). Nothing in
this module moves a file. A row with ``target_anchor`` and ``target_path`` is
declared a store artifact whose home is the store but that stays where it is until
athenaeum#3227: the rows listed in ``MOVES_WITH_3227`` in
``tests/storage/test_registry_complete.py`` (the test is the one list, so this prose
cannot go stale). Every other row's target is its current location.

Layering: pure data over the standard library, no import of any other athenaeum module.
"""

# ruff: noqa: E501  -- source_ref prose moved verbatim from store.py; kept greppable

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

__all__ = [
    "ALL",
    "ANCHORS",
    "ARTIFACT_REGISTRY",
    "ArtifactDeclaration",
    "FACES",
    "LEDGER_FREE_TEXT",
    "LEDGERS_WITHOUT_FREE_TEXT",
    "OPAQUE",
    "OPERATIONAL_SCOPES",
    "OUT_OF_STORE_LEDGERS",
    "PERSISTENCE_CLASSES",
    "PLACEMENT_BY_PAGE_TYPE",
    "PLACEMENT_DEFAULT",
    "ROUTE",
    "ROUTED_NAMESPACES",
    "SEALED_LEDGERS_WITH_FREE_TEXT",
    "SealedLedgerDecision",
    "STORE_NAMESPACES",
    "TREATMENTS",
    "UNDO_BY_NAMESPACE",
    "UNDO_COPY",
    "UNDO_EXEMPT",
    "UNDO_EXEMPT_NAMES",
    "UNDO_TREATMENTS",
    "UndoDecision",
    "VERIFY",
    "canonical_ledger",
    "placement",
    "privacy_treatment",
    "undo_decision",
    "undo_treatment",
]

#: The four R3 persistence classes (design note §5.2).
#: The local kinds a store row may name: the ones that live inside a store location
#: (``local._STORE_RESIDENT`` less the machine-local quiesce sentinel, which is a local row).
_STORE_RESIDENT_KINDS = frozenset({"config", "authority_manifest"})
PERSISTENCE_CLASSES = frozenset({"source", "derived", "operational", "config"})

#: The two R3 operational scopes (design note §5.2).
OPERATIONAL_SCOPES = frozenset({"store-durable", "machine-local"})

#: Which side of the storage seam an artifact is on.
FACES = frozenset({"store", "local"})

#: The namespaces a store location holds (``storage.backends.files``).
STORE_NAMESPACES = frozenset({"pages", "queue", "ledgers", "state", "config", "quarantine", "raw"})

#: Where a ``path`` is relative to. ``knowledge-root`` is the store root, ``cache`` the
#: machine-local cache directory, ``excluded-surface`` and ``off-corpus-surface`` the
#: roots of those two surfaces, ``operator-named`` a directory the operator chooses,
#: ``home`` the user's home-level config directory and ``package`` the installed package.
ANCHORS = frozenset(
    {
        "knowledge-root",
        "cache",
        "excluded-surface",
        "off-corpus-surface",
        "operator-named",
        "home",
        "package",
    }
)


# ---------------------------------------------------------------------------
# Privacy treatment and placement (athenaeum#3521)
#
# Every artifact has exactly one treatment, decided by what it is and never by the
# caller. ``privacy_treatment`` is the only reader; the facade's write path and the
# directory view's choke point both call it.
# ---------------------------------------------------------------------------

#: Free text. Classify; a private value goes to its vault and a pointer stands in, or it
#: is discarded; a class no rule places is refused. For a ledger only the declared
#: free-text fields are routed.
ROUTE = "route"
#: A machine record whose bytes are load-bearing. Classify; any private value refuses the
#: write, naming the class and field and never the value. The bytes are never changed.
VERIFY = "verify"
#: Not text, or already vault content. Never classified.
OPAQUE = "opaque"
TREATMENTS = frozenset({ROUTE, VERIFY, OPAQUE})

#: The artifact is placed by the configured routing of its page type.
PLACEMENT_BY_PAGE_TYPE = "page-type"
#: The artifact lives in the default location.
PLACEMENT_DEFAULT = "default"
PLACEMENTS = frozenset({PLACEMENT_BY_PAGE_TYPE, PLACEMENT_DEFAULT})

#: The namespaces whose objects are free text, so a write to one is routed. Every other
#: namespace is ``verify`` unless the object is declared otherwise.
ROUTED_NAMESPACES = frozenset({"raw", "quarantine", "queue", "pages"})

#: The namespaces whose objects are placed by the configured routing of their page type.
_PAGE_TYPE_NAMESPACES = frozenset({"pages"})

#: ``*`` in a ledger's field set: every field of the row may carry free text.
ALL = "*"

_DIRECTORY_LEDGERS = frozenset(
    {
        "_verdicts",
        "_transcript_receipts",
        "_witness_anchors",
        "_store_reviews",
        "_store_decisions",
    }
)


def _f(*names: str) -> frozenset[str]:
    return frozenset(names)


#: Ledger -> the row fields that can carry free text (it absorbed ``ledger_text``'s
#: three tables, athenaeum#3521). A ledger named
#: here is ``route`` for the fields it lists; one named in
#: :data:`LEDGERS_WITHOUT_FREE_TEXT` is ``verify``; a ledger in neither is ``verify``
#: too. A file ledger is keyed by its file name, a directory of month shards by
#: ``<directory>/``.
LEDGER_FREE_TEXT: Mapping[str, frozenset[str]] = {
    "_corrections_applied.jsonl": _f("submitter", "source"),
    "_merge_provenance.jsonl": _f(
        "aliases_added", "links_rewritten", "folded_sources", "page_uids"
    ),
    "_rename_provenance.jsonl": _f("old_name", "new_name", "reason", "by"),
    "_answers_closed.jsonl": _f("entity", "reason"),
    "_axiom_governance.jsonl": _f("reason"),
    "_calibration.jsonl": _f("reason", "note"),
    "_auto_apply_proposals.jsonl": _f("note"),
    "_decision_presentations.jsonl": _f("presentation"),
    "_triage_recommendations.jsonl": _f(
        "value",
        "rationale",
        "evidence",
        "basis",
        "ref",
        "decline_reason",
        "researcher_version",
    ),
    "_decisions_queue.jsonl": _f(ALL),
    "_dimension_proposals.jsonl": _f(
        "separates", "example_pairs", "name", "reason", "applies_to", "backfill_plan"
    ),
    "_drops.jsonl": _f("excerpt", "reason"),
    "_field_constraint_violations.jsonl": _f("value", "name"),
    "_type_rejected.jsonl": _f("name"),
    "_store_link_rejected.jsonl": _f("violations"),
    "_page_recompiles.jsonl": _f(ALL),
    "_policy_pack_edit_proposals.jsonl": _f("rationale", "proposed_diff"),
    "_quarantine.jsonl": _f("detail", "note"),
    "_reasoning_tier_decisions.jsonl": _f("reason"),
    "_relevance_policy_audit.jsonl": _f("rule", "before", "after", "command"),
    "_relevance_policy_edit_proposals.jsonl": _f("rationale", "note", "rule", "rule_key"),
    "_resolution_claims.jsonl": _f("note", "reason"),
    "_pending_retractions.jsonl": _f("reason"),
    "_rule_proposals.jsonl": _f("rule_yaml", "projected_impact", "rationale", "rule_name", "note"),
    "_schema_amendment_proposals.jsonl": _f("proposed_amendment", "field_group"),
    "_tier_movement_proposals.jsonl": _f("rationale"),
    "_supersessions.jsonl": _f("reason", "located_passages"),
    "_verdicts_history.jsonl": _f(ALL),
    "_verdicts/": _f("decided_by", "stale_reason", "basis"),
    "_transcript_receipts/": _f(
        "witness_paste", "witness_miss", "witness_ref", "transcript_entrypoint", "transcript_origin"
    ),
    "_store_decisions/": _f("question", "pages", "other_pages", "detail"),
}

#: In-store ledgers whose rows are ids, hashes, enums, counts and timestamps only.
LEDGERS_WITHOUT_FREE_TEXT: frozenset[str] = frozenset(
    {
        "_note_corrections_applied.jsonl",
        "_decision_budget_events.jsonl",
        "_decision_budget_shapes.jsonl",
        "_triage_agreement.jsonl",
        "_triage_settled.jsonl",
        "_privacy_clears.jsonl",
        "_raise_ledger.jsonl",
        "_raise_acceptance.jsonl",
        "_decay_sweep_records.jsonl",
        "_adapter_provenance_records.jsonl",
        "_redaction_ledger.jsonl",
        "_shape_rules_applied.jsonl",
        "_shape_rule_dispositions.jsonl",
        "_witness_anchors/",
        "_store_reviews/",
    }
)

#: Underscore-named ``.jsonl`` files that are not in-store ledgers: machine-local
#: kinds, the contacts root, the off-corpus surface and raw-tree files.
OUT_OF_STORE_LEDGERS: frozenset[str] = frozenset(
    {
        "_attribution_log.jsonl",
        "_attribution_memo.jsonl",
        "_attribution_observe_report_acks.jsonl",
        "_attribution_observe_reports.jsonl",
        "_contact_record_retirements.jsonl",
        "_index.jsonl",
        "_last_turn_topics.jsonl",
        "_ledger.jsonl",
        "_observation_supersessions.jsonl",
        "_observations.jsonl",
        "_push_records.jsonl",
        "_push_references.jsonl",
        "_resolved_contradictions.jsonl",
        "_retirements.jsonl",
        "_store_intake_dispatch.jsonl",
    }
)


@dataclass(frozen=True)
class SealedLedgerDecision:
    """The recorded decision for one ledger that seals its rows and declares free text."""

    treatment: str
    reason: str


#: Ledgers that seal their rows AND declare free-text fields, with the decision for each
#: (athenaeum#3521). A sealed row depends on its exact bytes, so a screen that rewrites a
#: field after the seal is computed breaks the seal; the decision is to route the fields
#: before the seal is computed, or to declare the ledger ``verify``. A ledger that seals
#: and declares text must be listed here; it is never left to the default.
SEALED_LEDGERS_WITH_FREE_TEXT: Mapping[str, SealedLedgerDecision] = {
    "_transcript_receipts/": SealedLedgerDecision(
        ROUTE,
        "Receipts are signed and anchored over their raw lines. Today's behaviour is kept: "
        "the declared witness fields are routed. athenaeum.transcript_receipts.append_receipt "
        "computes the seal from the line it built, before the facade screens it, so a routed "
        "field would stop matching its seal. Moving the screen ahead of the seal is a change "
        "outside the storage package and is tracked as an open question on athenaeum#3521.",
    ),
}


def canonical_ledger(name: str) -> str:
    """The declaration key of ledger object *name* (``wiki/``-relative or root-relative)."""
    head, sep, _rest = name.partition("/")
    if sep and head in _DIRECTORY_LEDGERS:
        return f"{head}/"
    return name


#: The name of a vault record, at any depth: ``sensitivity/<class>/<record id>.md``
#: (:data:`athenaeum.storage.screen.VAULT_RECORD_DIR`). It ends in ``.md``, which a
#: transaction vault version (``records/<type>/<uid>/<content hash>``, no suffix) never does.
#: A record is a private value by design and is never screened when a declared vault location
#: holds it; one written where no namespace owns it (a vault directory that is not a declared
#: location of the store that owns the tree) gets the same treatment instead of the undeclared
#: ``verify`` that would refuse every record (athenaeum#3225).
VAULT_RECORD_NAME = re.compile(r"(?:^|/)sensitivity/[A-Za-z0-9_-]+/[0-9a-f]{32}\.md$")


def privacy_treatment(namespace: str, name: str) -> str:
    """The one declared treatment of object *name* in *namespace*: ``route``, ``verify`` or ``opaque``.

    Decided by what the object is, never by the caller. A free-text namespace is ``route``;
    a ledger is ``route`` when it declares free-text fields, ``opaque`` when the object is
    not a ``.jsonl`` row file (a binary proof), and ``verify`` otherwise; a name no
    declaration covers is ``verify``, so an undeclared writer is refused the moment it
    stores a private value. One exception: a vault record (:data:`VAULT_RECORD_NAME`)
    that no namespace owns is ``opaque``.
    """
    if not namespace and VAULT_RECORD_NAME.search(name):
        return OPAQUE  # a vault record outside a declared vault location (athenaeum#3225)
    if namespace in ROUTED_NAMESPACES:
        return ROUTE
    if namespace == "ledgers":
        if not name.endswith(("/", ".jsonl")):
            return OPAQUE  # not rows: a proof or a state file, nothing to classify
        return ROUTE if canonical_ledger(name) in LEDGER_FREE_TEXT else VERIFY
    return VERIFY


def placement(namespace: str, name: str = "") -> str:
    """Where the artifact is placed: by its page type's configured routing, or the default.

    The declaration, not the caller, decides whether routing by page type applies
    (:func:`athenaeum.storage.routing.resolve` asks here).
    """
    del name  # reserved: a name-level declaration refines the namespace's
    return PLACEMENT_BY_PAGE_TYPE if namespace in _PAGE_TYPE_NAMESPACES else PLACEMENT_DEFAULT


# ---------------------------------------------------------------------------
# Undo treatment (athenaeum#3790)
#
# Every store artifact has exactly one undo treatment, decided by what it is and never by
# the caller: ``copy`` (a replace, delete or overwriting move first files the object's
# current bytes in the shared undo area, :mod:`athenaeum.storage.undo`) or ``exempt``
# (no copy). ``undo_treatment`` is the only reader; the facade's write path, the
# directory view's choke point and the transaction commit all call it. There is no
# per-caller flag.
# ---------------------------------------------------------------------------

#: A replace, delete or overwriting move first files the current bytes in the undo area.
UNDO_COPY = "copy"
#: No undo copy is ever taken.
UNDO_EXEMPT = "exempt"
UNDO_TREATMENTS = frozenset({UNDO_COPY, UNDO_EXEMPT})


@dataclass(frozen=True)
class UndoDecision:
    """The declared undo treatment of a namespace or a class of names, and why."""

    treatment: str
    reason: str


#: Every store namespace's undo treatment, with the reason. A namespace missing here has
#: no treatment, and ``tests/storage/test_undo_by_storage.py`` fails.
UNDO_BY_NAMESPACE: Mapping[str, UndoDecision] = {
    "pages": UndoDecision(
        UNDO_COPY,
        "Pages are compiled knowledge an operator may need back after a bad run "
        "(the athenaeum#3582 rulings: one undo window on every medium).",
    ),
    "raw": UndoDecision(
        UNDO_COPY,
        "Raw intake is source material; nothing can recompute it once replaced or removed.",
    ),
    "queue": UndoDecision(
        UNDO_COPY,
        "Queued questions and answers carry operator input that exists nowhere else.",
    ),
    "quarantine": UndoDecision(
        UNDO_COPY,
        "Held content is source material waiting for a decision; a release or a removal "
        "must be reversible within the window.",
    ),
    "config": UndoDecision(
        UNDO_COPY,
        "The store's configuration is edited by hand; a replaced copy cannot be recomputed.",
    ),
    "ledgers": UndoDecision(
        UNDO_EXEMPT,
        "Ledgers and manifests are run records: each row is the history of what a run did, "
        "and a rewrite is the ledger's own maintenance, not lost content.",
    ),
    "state": UndoDecision(
        UNDO_EXEMPT,
        "Run state (cursors, markers, leases, journals) is rewritten by every run and is "
        "recomputed by the next one.",
    ),
    "": UndoDecision(
        UNDO_COPY,
        "A file of a store that no namespace owns is still store content.",
    ),
}

#: Names exempt whatever their namespace, each with its reason. Checked before
#: :data:`UNDO_BY_NAMESPACE`, in order.
UNDO_EXEMPT_NAMES: tuple[tuple[re.Pattern[str], UndoDecision], ...] = (
    (
        VAULT_RECORD_NAME,
        UndoDecision(
            UNDO_EXEMPT,
            "A vault record is a private value. The undo area is a machine-local cache "
            "outside every vault, so a copy there would keep the value outside its vault "
            "and past an erasure (sensitivity_routing, erasure).",
        ),
    ),
    (
        re.compile(r"^records/[^/]+/[^/]+/[0-9a-f]+$"),
        UndoDecision(
            UNDO_EXEMPT,
            "A transaction vault version is create-only and content addressed: it is never "
            "replaced, and the sweep that removes it is erasure (storage.txn).",
        ),
    ),
    (
        re.compile(r"\.jsonl$"),
        UndoDecision(
            UNDO_EXEMPT,
            "A row file (a ledger, a ledger shard, an observation log) is a run record: "
            "each row is history in its own right, and a rewrite is the ledger's own "
            "maintenance, not lost content.",
        ),
    ),
    (
        re.compile(r"(?:^|/)_[^/]*(?<!\.md)(?<!\.yml)(?<!\.yaml)$"),
        UndoDecision(
            UNDO_EXEMPT,
            "An underscore-named machine file (a manifest, a state file, a key) is a run "
            "file that the run that writes it rebuilds. Underscore-named Markdown and YAML "
            "files are queues and settings people edit, and are copied.",
        ),
    ),
)


def undo_decision(namespace: str, name: str) -> UndoDecision:
    """The declared undo decision for object *name* in *namespace* (see :func:`undo_treatment`)."""
    for pattern, decision in UNDO_EXEMPT_NAMES:
        if pattern.search(name):
            return decision
    found = UNDO_BY_NAMESPACE.get(namespace)
    if found is None:
        return UNDO_BY_NAMESPACE[""]
    return found


def undo_treatment(namespace: str, name: str) -> str:
    """The one declared undo treatment of object *name* in *namespace*: ``copy`` or ``exempt``.

    Decided by what the object is, never by the caller: a name in
    :data:`UNDO_EXEMPT_NAMES` is ``exempt``; otherwise the namespace's entry in
    :data:`UNDO_BY_NAMESPACE` decides, and a namespace with no entry is treated like a
    file no namespace owns (``copy``).
    """
    return undo_decision(namespace, name).treatment


@dataclass(frozen=True)
class ArtifactDeclaration:
    """One artifact's declaration (design note §5.2, athenaeum#980 and athenaeum#3240).

    ``__post_init__`` enforces the R3 rule (exactly one persistence class; an
    ``operational`` row names exactly one scope and no other row names one) and the
    face rule: a ``store`` row names a namespace and no kind (except the ``config``
    kind); a ``local`` row names no namespace and either a kind or the reason it has
    none yet.
    """

    #: Short, stable identifier.
    name: str
    persistence_class: str
    operational_scope: str | None
    #: Human-readable root the artifact resolves under today.
    location: str
    #: Where in the source the artifact is named, plus the design reasoning.
    source_ref: str
    #: Base names of a fixed-name file, read by the S6b check that a machine-local file
    #: is not tracked (athenaeum#2994). Empty for a directory, a pattern or an operator
    #: chosen name.
    file_names: tuple[str, ...] = ()
    face: str = "store"
    #: The store namespace (``store`` rows only).
    namespace: str | None = None
    #: The :mod:`athenaeum.storage.local` kind (``local`` rows; the ``config`` row too).
    kind: str | None = None
    #: Why a ``local`` row has no kind yet.
    kind_pending: str = ""
    #: A ``store`` row whose file still sits in the cache until athenaeum#3227 moves it
    #: names here the cache kind the local face reaches it through meanwhile (athenaeum#3518).
    interim_kind: str | None = None
    anchor: str = "knowledge-root"
    #: Where it is today, relative to ``anchor``.
    path: str = ""
    shape: str = "file"
    #: The file and directory names the source uses for this artifact; the completeness
    #: test looks every name constant up here. Defaults to the last segment of ``path``.
    names: tuple[str, ...] = ()
    #: Content is private (files ``0600``): the excluded surface, private kinds.
    private: bool = False
    #: What a write to it does about privacy: ``route``, ``verify`` or ``opaque``. Left
    #: empty it is derived from what the row is (:func:`privacy_treatment`); a ledger's is
    #: always the one :data:`LEDGER_FREE_TEXT` / :data:`LEDGERS_WITHOUT_FREE_TEXT` declare.
    privacy_treatment: str = ""
    #: Where it is stored: ``page-type`` (the configured vault routing of its page type
    #: decides) or ``default``. Derived from the namespace when left empty.
    placement: str = ""
    #: What a replace or delete of it does about undo: ``copy`` or ``exempt``. Derived
    #: from what the row is (:func:`undo_treatment`); a store row only.
    undo_treatment: str = ""
    #: The ledger seals its rows (a signature or an external timestamp over exact bytes).
    seals_rows: bool = False
    #: An operator edits it by hand, so a copy changed on both sides is held for a person.
    hand_edited: bool = False
    #: Where it goes, when that differs from where it is (athenaeum#3227).
    target_anchor: str = ""
    target_path: str = ""
    #: Holds personal data (prompt text, identifiers, records about people). A ``local``
    #: row that does must be ``private``, so a file written later through its kind is
    #: created ``0600`` (athenaeum#3477).
    personal_data: bool = False
    #: The ``"<module path relative to src/athenaeum>:<CONSTANT>"`` entries that name this
    #: artifact in the source. The completeness test judges a constant by membership here,
    #: not by the bare file name, so a second constant naming an owned file is still
    #: flagged (athenaeum#3477).
    owners: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.persistence_class not in PERSISTENCE_CLASSES:
            raise ValueError(
                f"artifact {self.name!r}: persistence_class "
                f"{self.persistence_class!r} not in {sorted(PERSISTENCE_CLASSES)}"
            )
        if self.persistence_class == "operational":
            if self.operational_scope not in OPERATIONAL_SCOPES:
                raise ValueError(
                    f"artifact {self.name!r}: class 'operational' requires "
                    f"operational_scope in {sorted(OPERATIONAL_SCOPES)}, got "
                    f"{self.operational_scope!r}"
                )
        elif self.operational_scope is not None:
            raise ValueError(
                f"artifact {self.name!r}: class {self.persistence_class!r} must not "
                f"declare an operational_scope (got {self.operational_scope!r})"
            )
        if self.face not in FACES:
            raise ValueError(f"artifact {self.name!r}: face {self.face!r} not in {sorted(FACES)}")
        if self.anchor not in ANCHORS:
            raise ValueError(
                f"artifact {self.name!r}: anchor {self.anchor!r} not in {sorted(ANCHORS)}"
            )
        if self.shape not in ("file", "dir"):
            raise ValueError(f"artifact {self.name!r}: shape {self.shape!r} is not file or dir")
        if self.face == "store":
            if self.namespace not in STORE_NAMESPACES:
                raise ValueError(
                    f"artifact {self.name!r}: a store row needs a namespace in "
                    f"{sorted(STORE_NAMESPACES)}, got {self.namespace!r}"
                )
            if self.kind is not None and self.kind not in _STORE_RESIDENT_KINDS:
                raise ValueError(
                    f"artifact {self.name!r}: only the 'config' and 'authority_manifest' "
                    f"kinds live in a store, got {self.kind!r}"
                )
            if self.kind_pending:
                raise ValueError(f"artifact {self.name!r}: kind_pending belongs on local rows")
            if self.interim_kind is not None and not (
                self.anchor == "cache" and self.target_anchor and self.interim_kind != "config"
            ):
                raise ValueError(
                    f"artifact {self.name!r}: interim_kind belongs on a store row that sits in "
                    "the cache and waits for its move (it needs a target)"
                )
        else:
            if self.namespace is not None:
                raise ValueError(f"artifact {self.name!r}: a local row has no namespace")
            if (self.kind is None) == (not self.kind_pending):
                raise ValueError(
                    f"artifact {self.name!r}: a local row names a kind or says why it has none"
                )
            if self.target_anchor or self.target_path:
                raise ValueError(f"artifact {self.name!r}: only store rows have a target")
            if self.interim_kind is not None:
                raise ValueError(f"artifact {self.name!r}: only store rows have an interim_kind")
            if self.personal_data and not self.private:
                raise ValueError(
                    f"artifact {self.name!r}: a local row holding personal data must be private"
                )
        if bool(self.target_anchor) != bool(self.target_path):
            raise ValueError(f"artifact {self.name!r}: target_anchor and target_path go together")
        if self.target_anchor and self.target_anchor not in ANCHORS:
            raise ValueError(
                f"artifact {self.name!r}: target_anchor {self.target_anchor!r} not in "
                f"{sorted(ANCHORS)}"
            )
        if not self.names and self.path:
            object.__setattr__(self, "names", (self.path.rsplit("/", 1)[-1],))
        self._declare_privacy()

    def _declare_privacy(self) -> None:
        if self.face == "store":
            derived = privacy_treatment(cast(str, self.namespace), self.ledger_key)
            derived_placement = placement(cast(str, self.namespace))
        else:
            derived, derived_placement = OPAQUE, PLACEMENT_DEFAULT
        # A directory row reports its namespace's treatment; the objects inside it are
        # decided by their own names.
        derived_undo = (
            UNDO_EXEMPT
            if self.face != "store"
            else undo_treatment(
                cast(str, self.namespace),
                "" if self.shape == "dir" else self.path.rsplit("/", 1)[-1],
            )
        )
        if not self.undo_treatment:
            object.__setattr__(self, "undo_treatment", derived_undo)
        if self.undo_treatment != derived_undo:
            raise ValueError(
                f"artifact {self.name!r}: declares undo {self.undo_treatment} but the "
                f"tables say {derived_undo}"
            )
        if not self.privacy_treatment:
            object.__setattr__(self, "privacy_treatment", derived)
        if not self.placement:
            object.__setattr__(self, "placement", derived_placement)
        if self.privacy_treatment not in TREATMENTS:
            raise ValueError(
                f"artifact {self.name!r}: privacy_treatment {self.privacy_treatment!r} "
                f"not in {sorted(TREATMENTS)}"
            )
        if self.placement not in PLACEMENTS:
            raise ValueError(f"artifact {self.name!r}: placement {self.placement!r} is unknown")
        if (self.privacy_treatment, self.placement) != (derived, derived_placement):
            raise ValueError(
                f"artifact {self.name!r}: declares {self.privacy_treatment}/{self.placement} "
                f"but the tables say {derived}/{derived_placement}"
            )

    @property
    def ledger_key(self) -> str:
        """The key of a ledger row in :data:`LEDGER_FREE_TEXT`; ``""`` for any other row."""
        if self.face != "store" or self.namespace != "ledgers":
            return ""
        base = self.path.rsplit("/", 1)[-1]
        return f"{base}/" if self.shape == "dir" else base

    @property
    def target(self) -> tuple[str, str]:
        """``(anchor, path)`` where the artifact belongs; its own location when unmoved."""
        return (self.target_anchor or self.anchor, self.target_path or self.path)


#: Every artifact, store and local. See the module docstring for the rule and the
#: source of truth. The first block is the catalogue athenaeum#980 (R3, slice S5)
#: built, unchanged except for the added columns; the second block is athenaeum#3240.
ARTIFACT_REGISTRY: tuple[ArtifactDeclaration, ...] = (
    ArtifactDeclaration(
        name="raw-intake",
        persistence_class="source",
        operational_scope=None,
        location="raw root",
        source_ref="intake.py (design note §5.1: 'raw ... authoritative')",
        face="store",
        namespace="raw",
        anchor="knowledge-root",
        path="raw",
        shape="dir",
        owners=(
            "storage/raw_hold.py:RAW_DIRNAME",
            "storage/screen.py:RAW_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="compiled-wiki-pages",
        persistence_class="source",
        operational_scope=None,
        location="wiki root",
        source_ref="librarian.py (design note §5.1: 'wiki authoritative')",
        face="store",
        namespace="pages",
        anchor="knowledge-root",
        path="wiki",
        shape="dir",
        hand_edited=True,
    ),
    ArtifactDeclaration(
        name="preserved-log-area",
        persistence_class="source",
        operational_scope=None,
        location="knowledge root (operator-configured subdirectory)",
        source_ref="rules.py:987-1023 preserved_log_source_pointer/move-into-preserved-area (design note §2.3.1 names the directory; classified 'source' here, not 'config', because the directory HOLDS preserved raw log content — a retained source document, design note §5.1 — not an operator-authored behavioural declaration)",
        face="store",
        namespace="raw",
        anchor="operator-named",
        path="",
        shape="dir",
        names=(),
    ),
    ArtifactDeclaration(
        name="fts5-index-db",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="search.py:269 _DB_NAME (design note §5.1/§5.2 cache-dir 'yes' row)",
        face="local",
        kind="wiki_index",
        anchor="cache",
        path="wiki-index.db",
        private=False,
        owners=(
            "search.py:_DB_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="vector-collection",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="search.py:1335 _VECTOR_COLLECTION (design note §5.1)",
        face="local",
        kind="wiki_vectors",
        anchor="cache",
        path="wiki-vectors",
        shape="dir",
        private=False,
    ),
    ArtifactDeclaration(
        name="fts5-manifest",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="search.py:436 _FTS5_MANIFEST (design note §5.2 cache-dir 'yes' row)",
        face="local",
        kind="fts5_manifest",
        anchor="cache",
        path="fts5-manifest.json",
        private=False,
        owners=(
            "search.py:_FTS5_MANIFEST",
        ),
    ),
    ArtifactDeclaration(
        name="vector-manifest",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="search.py:437 _VECTOR_MANIFEST (design note §5.2 cache-dir 'yes' row)",
        face="local",
        kind="vector_manifest",
        anchor="cache",
        path="vector-manifest.json",
        private=False,
        owners=(
            "search.py:_VECTOR_MANIFEST",
        ),
    ),
    ArtifactDeclaration(
        name="raw-labels",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="storage.local kind raw_labels (athenaeum#4526): the name of each raw "
        "file, its stamp, and the private stores it belongs in; no content",
        face="local",
        kind="raw_labels",
        anchor="cache",
        path="raw-labels.json",
        private=True,
    ),
    ArtifactDeclaration(
        name="vector-generation-stamp",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="search.py:1342 _VECTOR_GENERATION (design note §5.1)",
        face="local",
        kind="wiki_vectors_generation",
        anchor="cache",
        path="wiki-vectors/.generation",
        names=(".generation",),
        private=False,
    ),
    ArtifactDeclaration(
        name="ingest-manifest",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="librarian.py:5878 INGEST_MANIFEST_NAME (design note §5.2 cache-dir 'yes' row: 'ingest ... manifests ... yes — from a full rebuild')",
        face="local",
        kind="ingest_manifest",
        anchor="cache",
        path="ingest-manifest.json",
        private=False,
        owners=(
            "librarian.py:INGEST_MANIFEST_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="auto-memory-manifest",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="librarian.py:6076 AUTO_MEMORY_MANIFEST_NAME (design note §5.2 cache-dir 'yes' row)",
        face="local",
        kind="auto_memory_manifest",
        anchor="cache",
        path="auto-memory-manifest.json",
        private=False,
        owners=(
            "librarian.py:AUTO_MEMORY_MANIFEST_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="pending-questions",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="answers.py '_pending_questions.md' (design note §5.2 table row 1)",
        face="store",
        namespace="queue",
        anchor="knowledge-root",
        path="wiki/_pending_questions.md",
        hand_edited=True,
        owners=(
            "queue_file.py:QUESTIONS_FILE",
            "queue_tombstones.py:PENDING_FILENAME",
            "storage/unused_records.py:_QUEUE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="pending-questions-archive",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="answers.py:24 '_pending_questions_archive.md' (design note §5.2 table row 1, '+ archives')",
        face="store",
        namespace="queue",
        anchor="knowledge-root",
        path="wiki/_pending_questions_archive.md",
        hand_edited=True,
        owners=("queue_tombstones.py:ARCHIVE_FILENAME",),
    ),
    ArtifactDeclaration(
        name="pending-merges",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="pending_merges.py '_pending_merges.md' (design note §5.2 table row 1)",
        face="store",
        namespace="queue",
        anchor="knowledge-root",
        path="wiki/_pending_merges.md",
        hand_edited=True,
        owners=(
            "prior_rulings.py:PENDING_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="pending-merges-archive",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="pending_merges.py:63 '_pending_merges_archive.md' (design note §5.2 table row 1, '+ archives')",
        face="store",
        namespace="queue",
        anchor="knowledge-root",
        path="wiki/_pending_merges_archive.md",
        hand_edited=True,
        owners=(
            "prior_rulings.py:ARCHIVE_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="quarantine-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="quarantine.py:81 QUARANTINE_LEDGER_FILENAME (design note §5.2 table row 2)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_quarantine.jsonl",
        owners=(
            "quarantine.py:QUARANTINE_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="merge-provenance-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="merge_provenance.py MERGE_PROVENANCE_FILENAME (design note §5.2 table row 3)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_merge_provenance.jsonl",
        owners=(
            "merge_provenance.py:MERGE_PROVENANCE_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="pending-retractions-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="retraction_cascade.py:64 RETRACTION_REVIEW_FILENAME (design note §5.2 table row 4)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_pending_retractions.jsonl",
        owners=(
            "retraction_cascade.py:RETRACTION_REVIEW_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="calibration-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="calibration.py:61 CALIBRATION_LEDGER_FILENAME (design note §5.2 table row 5)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_calibration.jsonl",
        owners=(
            "calibration.py:CALIBRATION_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="reasoning-tier-decisions-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="reasoning_tiers.py:368 REASONING_TIER_LOG_FILENAME (design note §5.2 table row 5)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_reasoning_tier_decisions.jsonl",
        owners=(
            "reasoning_tiers.py:REASONING_TIER_LOG_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="axiom-governance-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="axiom_governance.py:92 AXIOM_LEDGER_FILENAME (design note §5.2 table row 5)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_axiom_governance.jsonl",
        owners=(
            "axiom_governance.py:AXIOM_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="corrections-applied-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="corrections.py:1843 CORRECTIONS_LEDGER_FILENAME (design note §5.2 table row 5)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_corrections_applied.jsonl",
        owners=(
            "corrections.py:CORRECTIONS_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="note-corrections-applied-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="note_corrections.py NOTE_CORRECTIONS_LEDGER_FILENAME (issue athenaeum#1976; sibling of the corrections-applied-ledger row immediately above, same house-style duplicated appender §2.4 counts, not itself named in the design note §5.2 table)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_note_corrections_applied.jsonl",
        owners=(
            "note_corrections.py:NOTE_CORRECTIONS_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="shape-rules-applied-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="rules.py:1143 SHAPE_RULES_LEDGER_FILENAME (design note §5.2 table row 5)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_shape_rules_applied.jsonl",
        owners=(
            "rules.py:SHAPE_RULES_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="shape-rule-dispositions-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="rules.py:1183 SHAPE_RULE_DISPOSITIONS_FILENAME (design note §5.2 table row 5)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_shape_rule_dispositions.jsonl",
        owners=(
            "rules.py:SHAPE_RULE_DISPOSITIONS_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="rule-proposals-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="rule_proposals.py:140 RULE_PROPOSALS_LEDGER_FILENAME (sibling of the design note §5.2 table row 5 ledgers, same house-style duplicated appender §2.4 counts; not itself named in the table's prose but identical in shape and location)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_rule_proposals.jsonl",
        owners=(
            "rule_proposals.py:RULE_PROPOSALS_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="resolved-contradictions-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="raw root",
        source_ref="fingerprint.py:61 RESOLVED_CONTRADICTIONS_RELPATH (design note §5.2 table row 6)",
        face="store",
        namespace="raw",
        anchor="knowledge-root",
        path="raw/_resolved_contradictions.jsonl",
        names=("_resolved_contradictions.jsonl",),
    ),
    ArtifactDeclaration(
        name="observations-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="excluded surface root",
        source_ref="pii.py:1306 OBSERVATION_LOG_FILENAME (design note §5.2 table row 7)",
        face="store",
        namespace="pages",
        anchor="excluded-surface",
        path="_observations.jsonl",
        private=True,
        owners=(
            "pii.py:OBSERVATION_LOG_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="observation-supersessions-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="excluded surface root",
        source_ref="pii.py:1312 SUPERSESSION_LOG_FILENAME (design note §5.2 table row 7)",
        face="store",
        namespace="pages",
        anchor="excluded-surface",
        path="_observation_supersessions.jsonl",
        private=True,
        owners=(
            "pii.py:SUPERSESSION_LOG_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="spend-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="cache dir",
        source_ref="spend.py LEDGER_FILENAME 'spend.jsonl' (design note §5.2 table row 8 'spend.jsonl'). Issue athenaeum#980 AC4 relocated this ledger to wiki root; issue athenaeum#1601 (operator decision, 2026-09-15) WITHDREW that relocation and returned it to the cache dir, the same fix issue athenaeum#1591 made for push-records-ledger. R3's class/scope declaration is unchanged — 'store-durable' never implied 'wiki root'. spend.durable_ledger_path() now always resolves to the cache dir and ignores its wiki_root argument entirely; issue athenaeum#2467 removed the one-time stranded-ledger warning that argument used to feed. Every production write AND read call site still passes wiki_root= (librarian.py x3, drain.py, _cmd_drain.py, _cmd_lifecycle.py, status.py, backlog_price_sheet.py, ordinary_night_table.py, answers.py, query_topics.py + _cmd_query.py, memory_class_backfill.py), purely for call-signature stability now — see tests/test_spend.py::TestDurableLedgerPath::test_matrix_wiki_path_populated",
        face="local",
        kind="spend_ledger",
        anchor="cache",
        path="spend.jsonl",
        private=False,
        owners=(
            "spend.py:LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="push-records-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="cache dir",
        source_ref="push_metrics.py PUSH_RECORDS_FILENAME (design note §5.2 table row 8 '_push_records.jsonl'). Issue athenaeum#980 AC4 relocated this ledger to wiki root; issue athenaeum#1591 WITHDREW that relocation and returned it to the cache dir. R3's class/scope declaration is unchanged — what changed is that 'store-durable' never implied 'wiki root' (see push-references-ledger below, store-durable in the cache dir since athenaeum#980 itself), and issue athenaeum#749's acceptance ('outside the wiki corpus, so they never become claims and never enter the embedded index') was never retired — PR athenaeum#1080's own 'Ambiguities I resolved' §3 honoured the identical constraint for _decay_sweep_records.jsonl (athenaeum#969) and _push_references.jsonl. push_metrics.durable_push_records_path() now always resolves to the cache dir and ignores its wiki_root argument entirely; issue athenaeum#2467 removed the one-time stranded-ledger warning that argument used to feed (and, with it, this module's own _has_migrated_content() copy, which had no other caller) — see tests/test_push_metrics.py::TestDurablePushRecordsPath",
        face="local",
        kind="push_records",
        anchor="cache",
        path="_push_records.jsonl",
        private=False,
        owners=(
            "push_metrics.py:PUSH_RECORDS_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="push-references-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="cache dir",
        source_ref="push_metrics.py:82 REFERENCE_RECORDS_FILENAME '_push_references.jsonl' — sibling of push-records-ledger (same module, same durable/not-reconstructible shape) but not itself named in design note §5.2's table, so classified without relocation",
        face="local",
        kind="push_references",
        anchor="cache",
        path="_push_references.jsonl",
        private=False,
        owners=(
            "push_metrics.py:REFERENCE_RECORDS_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="raise-acceptance-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="knowledge root",
        source_ref="raise_acceptance_ledger.py ACCEPTANCE_LEDGER_FILENAME '_raise_acceptance.jsonl' (issue athenaeum#2938; docs/design/federation-raise-retract.md §4.4, §6.2, slice S5) — one disposition row per raise message (accepted, rejected with a reason code, or held), ids and metadata only: no page text and no source page identifier. Durable and not reconstructible, the install's own state in its store's ledgers namespace (moved from the cache dir by athenaeum#3660; its old file is the raise-acceptance-ledger-legacy row), never a page and never in the recall index. Same shape as push-records-ledger and drop-ledger; keeping it on a bench is a later slice (S14)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_raise_acceptance.jsonl",
        owners=(
            "raise_acceptance_ledger.py:ACCEPTANCE_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="raise-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="knowledge root",
        source_ref="raise_ledger.py RAISE_LEDGER_FILENAME '_raise_ledger.jsonl' (issue athenaeum#3001; docs/design/federation-raise-retract.md §4.3, §7.1, slice S4) — the raiser's record of each raise, keyed by raise_id and seq: ids and a payload hash, no page text. Durable and not reconstructible (the mapping from a raise_id to its source page exists nowhere else), the install's own state in its store's ledgers namespace (moved from the cache dir by athenaeum#3660; its old file is the raise-ledger-legacy row), never a page of any store and never in the recall index. A record file merged by record, never as text; keeping it on a bench is a later slice (S14)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_raise_ledger.jsonl",
        owners=(
            "raise_ledger.py:RAISE_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="raise-acceptance-ledger-legacy",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage/local.py _LEGACY_LEDGER_KINDS (issue athenaeum#3660) — where raise-acceptance-ledger sat before it moved into the store. No writer uses it: `athenaeum storage migrate` (raise_ledgers_migrate.py) reads it, appends to the store ledger the rows it lacks, verifies them and deletes the file",
        face="local",
        kind="legacy_raise_acceptance_ledger",
        anchor="cache",
        path="_raise_acceptance.jsonl",
        private=False,
    ),
    ArtifactDeclaration(
        name="raise-ledger-legacy",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage/local.py _LEGACY_LEDGER_KINDS (issue athenaeum#3660) — where raise-ledger sat before it moved into the store. No writer uses it: `athenaeum storage migrate` (raise_ledgers_migrate.py) reads it, appends to the store ledger the rows it lacks, verifies them and deletes the file",
        face="local",
        kind="legacy_raise_ledger",
        anchor="cache",
        path="_raise_ledger.jsonl",
        private=False,
    ),
    ArtifactDeclaration(
        name="store-review-state",
        persistence_class="operational",
        operational_scope="store-durable",
        location="knowledge root",
        source_ref="store_reviews.py:REVIEW_STATE_DIRNAME '_store_reviews/<store_id>.jsonl' (issue athenaeum#2992; docs/design/federation-store-access.md §8, slice S10) — one run record per completed cross-store review: review name, source store id, time, the source revision reviewed (the cursor) and integer counts. No source text. Durable and not reconstructible, the install's own state outside every store's wiki and raw roots; keeping it on a bench is a later slice (S8)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="_store_reviews",
        shape="dir",
        owners=(
            "store_reviews.py:REVIEW_STATE_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="drop-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="knowledge root",
        source_ref="drops.py:DROP_LEDGER_FILENAME '_drops.jsonl' (issue athenaeum#2609) — one row per raw file the entity loop consumed without creating or updating anything (ref, capped+PII-masked excerpt, drop stage, reason, run id, timestamp). Durable and not reconstructible — once a dropped raw file is deleted (the default ``librarian.drop_action`` — or re-evaluated past the ``athenaeum.never_ingest`` manifest's own window), this ledger is the only record the content ever existed — same shape as push-records-ledger/push-references-ledger above, not itself named in design note §5.2's table. The install's own state in its store's ledgers namespace (moved from the cache dir by athenaeum#3661; its old file is the drop-ledger-legacy row)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_drops.jsonl",
        owners=(
            "drops.py:DROP_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="drop-ledger-legacy",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage/local.py _LEGACY_LEDGER_KINDS (issue athenaeum#3661) — where drop-ledger sat before it moved into the store. No writer uses it: `athenaeum storage migrate` (drops_migrate.py) reads it, appends to the store ledger the rows it lacks, verifies them and deletes the file",
        face="local",
        kind="legacy_drop_ledger",
        anchor="cache",
        path="_drops.jsonl",
        private=False,
    ),
    ArtifactDeclaration(
        name="drop-quarantine",
        persistence_class="operational",
        operational_scope="store-durable",
        location="knowledge root",
        source_ref="drops.py:DROP_QUARANTINE_DIRNAME 'drop-quarantine' (issue athenaeum#2609) — READ-ONLY since athenaeum#3618: no writer creates a new quarantine here, because a dropped raw file's bytes now go to the shared undo area (``librarian.drop_action: quarantine``). The row stays because ``athenaeum drops restore`` still reads what an earlier release left in the store's quarantine namespace under drop-quarantine/ (written by athenaeum#3661, or copied in by ``athenaeum storage migrate`` from the drop-quarantine-legacy row's old directory), and that step still writes it; a file there is never deleted by an upgrade",
        face="store",
        namespace="quarantine",
        anchor="knowledge-root",
        path="wiki/_quarantine/drop-quarantine",
        shape="dir",
        owners=(
            "drops.py:DROP_QUARANTINE_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="drop-quarantine-legacy",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage/local.py legacy_drop_quarantine (issue athenaeum#3661) — where drop-quarantine sat before it moved into the store. No writer uses it: `athenaeum storage migrate` (drops_migrate.py) copies each file into the store's quarantine, verifies it there and deletes it",
        face="local",
        kind="legacy_drop_quarantine",
        anchor="cache",
        path="drop-quarantine",
        shape="dir",
        private=True,
    ),
    ArtifactDeclaration(
        name="decay-sweep-records-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="knowledge root",
        source_ref="decay_sweep.py SWEEP_LEDGER_FILENAME — durable and not reconstructible, one of the §2.4 duplicated appenders, but outside §5.2's named table rows. In its store's ledgers namespace (moved from the cache dir by athenaeum#3662; its old file is the decay-sweep-records-ledger-legacy row)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_decay_sweep_records.jsonl",
        owners=(
            "decay_sweep.py:SWEEP_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="decay-sweep-records-ledger-legacy",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage/local.py _LEGACY_LEDGER_KINDS (issue athenaeum#3662) — where decay-sweep-records-ledger sat before it moved into the store. No writer uses it: `athenaeum storage migrate` (sweep_provenance_redaction_migrate.py) reads it, appends to the store ledger the rows it lacks, verifies them and deletes the file",
        face="local",
        kind="legacy_decay_sweep_records",
        anchor="cache",
        path="_decay_sweep_records.jsonl",
        private=False,
    ),
    ArtifactDeclaration(
        name="corrections-entity-registry",
        persistence_class="operational",
        operational_scope="store-durable",
        location="knowledge root",
        source_ref="corrections_registry.py load_registry() 'registry.json' — named in design note §2.3.1's wider sweep paragraph as 'operator-authored', but its own module documents it as a machine-maintained entity-handle map built from applied corrections, not an operator declaration; classified 'operational' against R3's own box definition (§5.2) rather than 'config'",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="registry.json",
    ),
    ArtifactDeclaration(
        name="compiled-exempt-manifest",
        persistence_class="operational",
        operational_scope="store-durable",
        location="knowledge root",
        source_ref="compiled_exempt.py:55 COMPILED_EXEMPT_FILENAME 'compiled-exempt.json' — named in design note §2.3.1's wider sweep paragraph, but its own module docstring calls it 'a durable decision' recording per-file retain dispositions, not an operator-authored behavioural declaration; classified 'operational' against R3's own box definition (§5.2) rather than 'config'",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="compiled-exempt.json",
        owners=(
            "compiled_exempt.py:COMPILED_EXEMPT_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="zero-yield-state",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="zero_yield.py:57 STATE_NAME 'zero_yield_state.json' (design note §5.2 table row 9)",
        file_names=("zero_yield_state.json",),
        face="local",
        kind="zero_yield_state",
        anchor="cache",
        path="zero_yield_state.json",
        private=False,
        owners=(
            "zero_yield.py:STATE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="killswitch-state",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="killswitch.py:100 state_path() 'disabled' (design note §5.2 table row 9)",
        file_names=("disabled",),
        face="local",
        kind="kill_switch",
        anchor="cache",
        path="disabled",
    ),
    ArtifactDeclaration(
        name="store-access-evidence",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="store_access_evidence.py STATE_NAME 'store_access_evidence.json' (access S5, athenaeum#2991: this machine's last fetch and push outcome per location; describes this machine's access to a host, so it is machine-local)",
        face="local",
        kind="store_access_evidence",
        anchor="cache",
        path="store_access_evidence.json",
        private=False,
        owners=(
            "store_access_evidence.py:STATE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="shape-rules",
        persistence_class="config",
        operational_scope=None,
        location="knowledge root",
        source_ref="rules.py:740 'rules/*.yaml' (design note §5.2 R3 box, issue athenaeum#980 AC5)",
        face="store",
        namespace="config",
        anchor="knowledge-root",
        path="rules",
        shape="dir",
        hand_edited=True,
    ),
    ArtifactDeclaration(
        name="entity-templates",
        persistence_class="config",
        operational_scope=None,
        location="knowledge root",
        source_ref="init.py 'templates/' (design note §5.2 R3 box, issue athenaeum#980 AC5)",
        face="store",
        namespace="config",
        anchor="knowledge-root",
        path="templates",
        shape="dir",
        hand_edited=True,
    ),
    ArtifactDeclaration(
        name="authority-manifest",
        persistence_class="config",
        operational_scope=None,
        location="knowledge root",
        source_ref="authority.py:257,260 'authority-manifest.yaml' (design note §5.2 R3 box, issue athenaeum#980 AC5)",
        face="store",
        namespace="config",
        kind="authority_manifest",
        anchor="knowledge-root",
        path="authority-manifest.yaml",
        hand_edited=True,
        owners=("authority.py:_MANIFEST_FILENAME",),
    ),
    ArtifactDeclaration(
        name="athenaeum-config",
        persistence_class="config",
        operational_scope=None,
        location="knowledge root",
        source_ref="config.py:185 'athenaeum.yaml' (design note §5.2 R3 box, issue athenaeum#980 AC5)",
        face="store",
        namespace="config",
        kind="config",
        anchor="knowledge-root",
        path="athenaeum.yaml",
        hand_edited=True,
    ),
    ArtifactDeclaration(
        name="store-access-declaration",
        persistence_class="config",
        operational_scope=None,
        location="surface root (_store/access.yaml)",
        source_ref="store_access.py DECLARATION_RELPATH (design note federation-store-access §5, issue athenaeum#2772)",
        face="store",
        namespace="config",
        anchor="knowledge-root",
        path="wiki/_store/access.yaml",
        names=("_store/access.yaml",),
        hand_edited=True,
        owners=(
            "store_access.py:DECLARATION_RELPATH",
        ),
    ),
    ArtifactDeclaration(
        name="store-settings-record",
        persistence_class="config",
        operational_scope=None,
        location="knowledge root (wiki/_store/settings-seen)",
        source_ref="storage/config_file.py note_settings (issue athenaeum#4552)",
        face="store",
        namespace="config",
        anchor="knowledge-root",
        path="wiki/_store/settings-seen",
        names=("_store/settings-seen", "wiki/_store/settings-seen"),
        owners=("storage/local.py:SETTINGS_RECORD_RELPATH",),
    ),
    ArtifactDeclaration(
        name="store-review-criteria",
        persistence_class="config",
        operational_scope=None,
        location="surface root (_store/reviews/<name>.md)",
        source_ref="store_access.py (design note federation-store-access §8, issue athenaeum#2772)",
        face="store",
        namespace="config",
        anchor="knowledge-root",
        path="wiki/_store/reviews",
        shape="dir",
        hand_edited=True,
    ),
    ArtifactDeclaration(
        name="store-members-view",
        persistence_class="derived",
        operational_scope=None,
        location="surface root (_store/members.yaml)",
        source_ref="access/writers.py _MEMBERS_FILE (derived view, never read back; issue athenaeum#3301)",
        face="store",
        namespace="config",
        anchor="knowledge-root",
        path="wiki/_store/members.yaml",
        names=("_store/members.yaml",),
        owners=("access/writers.py:_MEMBERS_FILE",),
    ),
    ArtifactDeclaration(
        name="off-corpus-fts5-index-db",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir (off-corpus/ subdirectory)",
        source_ref="off_corpus.py _OFF_CORPUS_CACHE_SUBDIR (issue athenaeum#984 AC1, design note §8 table row 1: 'a surface declaring purgeable, plus derived artifacts scoped to it')",
        face="local",
        kind=None,
        kind_pending="off-corpus derived index shard; no kind registered for the off-corpus cache subdirectory",
        anchor="cache",
        path="off-corpus/wiki-index.db",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="off-corpus-vector-collection",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir (off-corpus/ subdirectory)",
        source_ref="off_corpus.py _OFF_CORPUS_CACHE_SUBDIR (issue athenaeum#984 AC1, design note §8 table row 1)",
        face="local",
        kind=None,
        kind_pending="off-corpus derived index shard; no kind registered for the off-corpus cache subdirectory",
        anchor="cache",
        path="off-corpus/wiki-vectors",
        shape="dir",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="off-corpus-ledger-shard",
        persistence_class="operational",
        operational_scope="store-durable",
        location="off-corpus purgeable surface (storage.adapters.<off_corpus.adapter>.surface_root)",
        source_ref="off_corpus.py LEDGER_DIRNAME (issue athenaeum#984 AC3, design note §8 table row 3: 'an operational/store-durable artifact on a purgeable surface (R3)')",
        face="store",
        namespace="pages",
        anchor="off-corpus-surface",
        path="_verdicts",
        shape="dir",
        names=(),
        private=True,
        owners=(
            "storage/off_corpus_route.py:LEDGER_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="off-corpus-retirements-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="off-corpus purgeable surface (storage.adapters.<off_corpus.adapter>.surface_root)",
        source_ref="retire_targets.py OFF_CORPUS_RETIREMENT_LEDGER (issue athenaeum#3477) — each off-corpus retirement and its reason: uid, relative path and reason, never content. Found by the widened completeness scan",
        face="store",
        namespace="pages",
        anchor="off-corpus-surface",
        path="_retirements.jsonl",
        private=True,
        personal_data=True,
        owners=(
            "retire_targets.py:OFF_CORPUS_RETIREMENT_LEDGER",
        ),
    ),
    # -- rows added by athenaeum#3240 ---------------------------------------
    ArtifactDeclaration(
        name="auto-apply-proposals-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="auto_apply_proposals.py AUTO_APPLY_PROPOSALS_LEDGER_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_auto_apply_proposals.jsonl",
        owners=(
            "auto_apply_proposals.py:AUTO_APPLY_PROPOSALS_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="decision-budget-events-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="decision_budget.py DECISION_BUDGET_EVENTS_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_decision_budget_events.jsonl",
        owners=(
            "decision_budget.py:DECISION_BUDGET_EVENTS_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="decision-budget-shapes-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="decision_budget.py DECISION_BUDGET_SHAPES_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_decision_budget_shapes.jsonl",
        owners=(
            "decision_budget.py:DECISION_BUDGET_SHAPES_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="triage-recommendations-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="triage_recommendations.py RECOMMENDATIONS_FILENAME (athenaeum#4155)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_triage_recommendations.jsonl",
        owners=(
            "triage_recommendations.py:RECOMMENDATIONS_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="triage-agreement-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="triage_agreement.py AGREEMENT_FILENAME (athenaeum#4360)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_triage_agreement.jsonl",
        owners=(
            "triage_agreement.py:AGREEMENT_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="triage-settled-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="triage_settled.py SETTLED_FILENAME (athenaeum#4361)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_triage_settled.jsonl",
        owners=(
            "triage_settled.py:SETTLED_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="privacy-clears-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="storage/clears.py CLEARS_FILENAME (athenaeum#3999)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_privacy_clears.jsonl",
        owners=(
            "storage/clears.py:CLEARS_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="decision-presentations-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="decision_presentations.py PRESENTATIONS_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_decision_presentations.jsonl",
        owners=(
            "decision_presentations.py:PRESENTATIONS_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="decisions-migrated-queue",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="decisions.py MIGRATED_QUEUE_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_decisions_queue.jsonl",
        owners=(
            "decisions.py:MIGRATED_QUEUE_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="dimension-proposals-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="dimension_proposals.py DIMENSION_PROPOSALS_LEDGER_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_dimension_proposals.jsonl",
        owners=(
            "dimension_proposals.py:DIMENSION_PROPOSALS_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="rename-provenance-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="entity_rename.py RENAME_PROVENANCE_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_rename_provenance.jsonl",
        owners=(
            "entity_rename.py:RENAME_PROVENANCE_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="field-constraint-violations-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="field_constraints.py FIELD_CONSTRAINT_LEDGER_NAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_field_constraint_violations.jsonl",
        owners=(
            "field_constraints.py:FIELD_CONSTRAINT_LEDGER_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="page-recompiles-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="page_recompile_plan.py PAGE_RECOMPILE_LEDGER_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_page_recompiles.jsonl",
        owners=(
            "page_recompile_plan.py:PAGE_RECOMPILE_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="policy-pack-edit-proposals-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="policy_pack_edit_proposals.py POLICY_PACK_EDIT_PROPOSALS_LEDGER_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_policy_pack_edit_proposals.jsonl",
        owners=(
            "policy_pack_edit_proposals.py:POLICY_PACK_EDIT_PROPOSALS_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="relevance-policy-audit-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="relevance_policy_edit.py AUDIT_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_relevance_policy_audit.jsonl",
        owners=(
            "relevance_policy_edit.py:AUDIT_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="relevance-policy-edit-proposals-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="relevance_policy_edit.py PROPOSALS_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_relevance_policy_edit_proposals.jsonl",
        owners=(
            "relevance_policy_edit.py:PROPOSALS_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="resolution-claims-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="resolution_claims.py RESOLUTION_CLAIMS_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_resolution_claims.jsonl",
        owners=(
            "resolution_claims.py:RESOLUTION_CLAIMS_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="schema-amendment-proposals-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="schema_amendment_proposals.py SCHEMA_AMENDMENT_PROPOSALS_LEDGER_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_schema_amendment_proposals.jsonl",
        owners=(
            "schema_amendment_proposals.py:SCHEMA_AMENDMENT_PROPOSALS_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="store-link-rejected-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="store_links.py STORE_LINK_REJECTED_LEDGER_NAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_store_link_rejected.jsonl",
        owners=(
            "store_links.py:STORE_LINK_REJECTED_LEDGER_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="supersessions-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="supersession.py SUPERSESSION_LEDGER_NAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_supersessions.jsonl",
        owners=(
            "supersession.py:SUPERSESSION_LEDGER_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="tier-movement-proposals-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="tier_movement_proposals.py TIER_MOVEMENT_PROPOSALS_LEDGER_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_tier_movement_proposals.jsonl",
        owners=(
            "tier_movement_proposals.py:TIER_MOVEMENT_PROPOSALS_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="answers-closed-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="answers_closed.py ANSWERS_CLOSED_LEDGER_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_answers_closed.jsonl",
        owners=(
            "answers_closed.py:ANSWERS_CLOSED_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="tier-movement-report",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="tier_movement_proposals.py TIER_MOVEMENT_REPORT_FILENAME",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="wiki/_tier_movement_report.json",
        owners=(
            "tier_movement_proposals.py:TIER_MOVEMENT_REPORT_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="type-rejected-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="wiki_write_guard.py TYPE_REJECTED_LEDGER_NAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_type_rejected.jsonl",
        owners=(
            "wiki_write_guard.py:TYPE_REJECTED_LEDGER_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="verdicts-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="verdicts.py LEDGER_DIRNAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_verdicts",
        shape="dir",
        owners=(
            "verdicts.py:LEDGER_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="verdicts-history-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="verdicts.py HISTORY_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_verdicts/_verdicts_history.jsonl",
        owners=(
            "verdicts.py:HISTORY_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="verdict-epoch-registry",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="verdicts.py EPOCH_REGISTRY_FILENAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_verdicts/_verdicts_epochs.json",
        owners=(
            "verdicts.py:EPOCH_REGISTRY_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="receipt-seals",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="receipt_sealers.py SEALS_DIRNAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_verdicts/_seals",
        shape="dir",
        owners=(
            "receipt_sealers.py:SEALS_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="receipt-seal-anchors",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="receipt_sealers.py ANCHORS_DIRNAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_verdicts/_seals/anchors",
        shape="dir",
        owners=(
            "receipt_sealers.py:ANCHORS_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="transcript-receipts",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="transcript_receipts.py RECEIPTS_DIRNAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_transcript_receipts",
        shape="dir",
        seals_rows=True,
        names=("_transcript_receipts",),
        owners=("transcript_receipts.py:RECEIPTS_DIRNAME",),
    ),
    ArtifactDeclaration(
        name="witness-anchors",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="witness_anchor.py WITNESS_ANCHORS_DIRNAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_witness_anchors",
        shape="dir",
        seals_rows=True,
        owners=(
            "witness_anchor.py:WITNESS_ANCHORS_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="witness-anchor-proofs",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="witness_anchor.py WITNESS_ANCHOR_PROOFS_DIRNAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_witness_anchors/proofs",
        shape="dir",
        owners=(
            "witness_anchor.py:WITNESS_ANCHOR_PROOFS_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="store-decisions-queue",
        persistence_class="operational",
        operational_scope="store-durable",
        location="knowledge root",
        source_ref="store_decisions.py QUEUE_DIRNAME",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="_store_decisions",
        shape="dir",
        owners=(
            "store_decisions.py:QUEUE_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="parked-corrections",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="corrections.py PARKED_CORRECTIONS_FILENAME",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="wiki/_corrections_parked.json",
        owners=(
            "corrections.py:PARKED_CORRECTIONS_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="quarantine-candidates",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="run_bookkeeping.py QUARANTINE_CANDIDATE_MANIFEST_NAME",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="wiki/_quarantine_candidates.json",
        owners=(
            "run_bookkeeping.py:QUARANTINE_CANDIDATE_MANIFEST_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="stuck-files-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="stuck_ledger.py STUCK_MANIFEST_NAME",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="wiki/_stuck_files.json",
        owners=(
            "stuck_ledger.py:STUCK_MANIFEST_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="note-progress",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="note_progress.py NOTE_PROGRESS_NAME (athenaeum#4562)",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="wiki/_note_progress.json",
        owners=(
            "note_progress.py:NOTE_PROGRESS_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="never-ingest-holdouts",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="stuck_ledger.py NEVER_INGEST_HOLDOUT_MANIFEST_NAME",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="wiki/_never_ingest_holdouts.json",
        owners=(
            "stuck_ledger.py:NEVER_INGEST_HOLDOUT_MANIFEST_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="uncompared-names",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="stuck_ledger.py UNCOMPARED_NAMES_MANIFEST_NAME",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="wiki/_uncompared_names.json",
        owners=(
            "stuck_ledger.py:UNCOMPARED_NAMES_MANIFEST_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="subject-registry",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="subject_population.py SUBJECT_REGISTRY_FILENAME",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="wiki/_subject_registry.json",
        owners=(
            "subject_population.py:SUBJECT_REGISTRY_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="retired-names",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="tiers.py _RETIRED_NAMES_FILENAME",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="wiki/_retired_names.yaml",
        owners=(
            "tiers.py:_RETIRED_NAMES_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="storage-layout-stamp",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref=(
            "layout_migrate.py LAYOUT_STAMP_NAME: the layout version `athenaeum storage "
            "migrate --apply` records once every pending migrate step finished; `athenaeum "
            "run` compares it with the registered steps (athenaeum#3659)"
        ),
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="wiki/_storage_layout.json",
        owners=(
            "layout_migrate.py:LAYOUT_STAMP_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="fold-evidence",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="verdict_effects.py FOLD_EVIDENCE_DIRNAME",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="wiki/_fold_evidence",
        shape="dir",
        owners=(
            "verdict_effects.py:FOLD_EVIDENCE_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="page-recompile-apply-journal",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="page_recompile_apply.py JOURNAL_FILENAME",
        face="store",
        namespace="state",
        anchor="knowledge-root",
        path="wiki/_page_recompile_apply.journal.json",
        owners=(
            "page_recompile_apply.py:JOURNAL_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="deferred-work-manifest",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="librarian.py DEFERRED_MANIFEST_NAME",
        face="store",
        namespace="queue",
        anchor="knowledge-root",
        path="wiki/_deferred_work.md",
        hand_edited=True,
        owners=(
            "librarian.py:DEFERRED_MANIFEST_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="pii-allowlist",
        persistence_class="config",
        operational_scope=None,
        location="wiki root",
        source_ref="storage/allowed.py ALLOWLIST_FILENAME",
        face="store",
        namespace="config",
        anchor="knowledge-root",
        path="wiki/_pii-allowlist.yml",
        hand_edited=True,
        owners=(
            "storage/allowed.py:ALLOWLIST_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="field-constraints",
        persistence_class="config",
        operational_scope=None,
        location="wiki root",
        source_ref="field_constraints.py FIELD_CONSTRAINTS_FILENAME (wiki/_schema/)",
        face="store",
        namespace="config",
        anchor="knowledge-root",
        path="wiki/_schema/field-constraints.md",
        hand_edited=True,
        owners=(
            "field_constraints.py:FIELD_CONSTRAINTS_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="relevance-policy",
        persistence_class="config",
        operational_scope=None,
        location="wiki root",
        source_ref="relevance_policy.py POLICY_FILENAME (wiki/_schema/)",
        face="store",
        namespace="config",
        anchor="knowledge-root",
        path="wiki/_schema/relevance-policy.md",
        hand_edited=True,
        owners=(
            "relevance_policy.py:POLICY_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="quarantine-area",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="quarantine.py QUARANTINE_DIR_NAME",
        face="store",
        namespace="quarantine",
        anchor="knowledge-root",
        path="wiki/_quarantine",
        shape="dir",
        owners=(
            "quarantine.py:QUARANTINE_DIR_NAME",
            "storage/raw_hold.py:PARKED_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="type-rejected-pages",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="wiki_write_guard.py TYPE_REJECTED_DIR_NAME",
        face="store",
        namespace="quarantine",
        anchor="knowledge-root",
        path="wiki/_type_rejected",
        shape="dir",
        owners=(
            "wiki_write_guard.py:TYPE_REJECTED_DIR_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="field-constraint-rejected-pages",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="field_constraints.py FIELD_CONSTRAINT_REJECTED_DIR_NAME",
        face="store",
        namespace="quarantine",
        anchor="knowledge-root",
        path="wiki/_field_constraint_rejected",
        shape="dir",
        owners=(
            "field_constraints.py:FIELD_CONSTRAINT_REJECTED_DIR_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="store-link-rejected-pages",
        persistence_class="operational",
        operational_scope="store-durable",
        location="wiki root",
        source_ref="store_links.py STORE_LINK_REJECTED_DIR_NAME",
        face="store",
        namespace="quarantine",
        anchor="knowledge-root",
        path="wiki/_store_link_rejected",
        shape="dir",
        owners=(
            "store_links.py:STORE_LINK_REJECTED_DIR_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="store-raw-intake",
        persistence_class="source",
        operational_scope=None,
        location="raw root",
        source_ref="storage/raw_hold.py STORE_RAW_DIRNAME",
        face="store",
        namespace="raw",
        anchor="knowledge-root",
        path="raw/_stores",
        shape="dir",
        owners=(
            "storage/raw_hold.py:STORE_RAW_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="contact-record-retirements-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="excluded surface root",
        source_ref="pii.py RECORD_RETIREMENT_LOG_FILENAME",
        face="store",
        namespace="pages",
        anchor="excluded-surface",
        path="_contact_record_retirements.jsonl",
        names=("_contact_record_retirements.jsonl",),
        private=True,
        owners=(
            "pii.py:RECORD_RETIREMENT_LOG_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="attribution-log",
        persistence_class="operational",
        operational_scope="store-durable",
        location="excluded surface root",
        source_ref="pii_attribution.py ATTRIBUTION_LOG_FILENAME",
        face="store",
        namespace="pages",
        anchor="excluded-surface",
        path="_attribution_log.jsonl",
        names=("_attribution_log.jsonl",),
        private=True,
        owners=(
            "pii_attribution.py:ATTRIBUTION_LOG_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="attribution-key",
        persistence_class="operational",
        operational_scope="store-durable",
        location="excluded surface root",
        source_ref="pii_attribution.py ATTRIBUTION_KEY_FILENAME",
        face="store",
        namespace="pages",
        anchor="excluded-surface",
        path="_attribution/_key",
        names=("_attribution/_key",),
        private=True,
        owners=(
            "pii_attribution.py:ATTRIBUTION_KEY_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="privacy-card-index",
        persistence_class="derived",
        operational_scope=None,
        location="a private location's root",
        source_ref=(
            "storage/cards.py _INDEX_FILENAME (sensitivity/<rule>/_index.jsonl, "
            "athenaeum#3999), rebuilt from the cards beside it"
        ),
        face="store",
        namespace="pages",
        anchor="excluded-surface",
        path="sensitivity/<rule>/_index.jsonl",
        private=True,
        owners=(
            "storage/cards.py:_INDEX_FILENAME",
            "storage/unused_records.py:_INDEX_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="whole-page-questions",
        persistence_class="operational",
        operational_scope="store-durable",
        location="a private location's root",
        source_ref=(
            "questions_aside.py SET_ASIDE_NAME (whole-pages/_questions.md, athenaeum#4486): the "
            "queue items that quoted a page a privacy rule moved there"
        ),
        face="store",
        namespace="pages",
        anchor="excluded-surface",
        path="whole-pages/_questions.md",
        private=True,
        owners=(
            "questions_aside.py:SET_ASIDE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="attribution-suspects",
        persistence_class="operational",
        operational_scope="store-durable",
        location="excluded surface root",
        source_ref="pii_attribution.py ATTRIBUTION_SUSPECTS_DIRNAME",
        face="store",
        namespace="pages",
        anchor="excluded-surface",
        path="_attribution/suspects",
        shape="dir",
        names=("_attribution/suspects",),
        private=True,
        owners=(
            "pii_attribution.py:ATTRIBUTION_SUSPECTS_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="attribution-memo",
        persistence_class="operational",
        operational_scope="store-durable",
        location="excluded surface root",
        source_ref="pii_attribution.py ATTRIBUTION_MEMO_FILENAME",
        face="store",
        namespace="pages",
        anchor="excluded-surface",
        path="_attribution_memo.jsonl",
        names=("_attribution_memo.jsonl",),
        private=True,
        owners=(
            "pii_attribution.py:ATTRIBUTION_MEMO_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="attribution-observe-reports",
        persistence_class="operational",
        operational_scope="store-durable",
        location="excluded surface root",
        source_ref="pii_attribution.py ATTRIBUTION_OBSERVE_REPORT_FILENAME",
        face="store",
        namespace="pages",
        anchor="excluded-surface",
        path="_attribution_observe_reports.jsonl",
        names=("_attribution_observe_reports.jsonl",),
        private=True,
        owners=(
            "pii_attribution.py:ATTRIBUTION_OBSERVE_REPORT_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="attribution-observe-report-acks",
        persistence_class="operational",
        operational_scope="store-durable",
        location="excluded surface root",
        source_ref="pii_attribution.py ATTRIBUTION_OBSERVE_REPORT_ACK_FILENAME",
        face="store",
        namespace="pages",
        anchor="excluded-surface",
        path="_attribution_observe_report_acks.jsonl",
        names=("_attribution_observe_report_acks.jsonl",),
        private=True,
        owners=(
            "pii_attribution.py:ATTRIBUTION_OBSERVE_REPORT_ACK_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="remote-audit-log",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="access/audit_log.py AUDIT_LOG_FILENAME",
        face="local",
        kind="audit_log",
        anchor="cache",
        path="remote-audit.jsonl",
        private=True,
        owners=(
            "access/audit_log.py:AUDIT_LOG_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="access-audit-log",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_audit",
        face="local",
        kind="access_audit",
        anchor="cache",
        path="access-audit.jsonl",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-audit-segment",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_audit_segment (athenaeum#4171): closed segments of the access-audit ledger",
        face="local",
        kind="access_audit_segment",
        anchor="cache",
        path="access-audit-segments/{key}.jsonl",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-audit-manifest",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_audit_manifest (athenaeum#4171): its segment and archive list; no content",
        face="local",
        kind="access_audit_manifest",
        anchor="cache",
        path="access-audit.manifest.json",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-audit-archive",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_audit_archive (athenaeum#4171): compressed segments past a bound",
        face="local",
        kind="access_audit_archive",
        anchor="cache",
        path="access-audit-archive/{key}.jsonl.gz",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-audit-lock",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_audit_lock (athenaeum#4171): held while a row is appended or a segment moved",
        face="local",
        kind="access_audit_lock",
        anchor="cache",
        path="access-audit.lock",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-decision-segment",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_decision_segment (athenaeum#4171): closed segments of a decision chain; identifiers only",
        face="local",
        kind="access_decision_segment",
        anchor="cache",
        path="access-decision-segments/{key}.jsonl",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="access-decision-manifest",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_decision_manifest (athenaeum#4171): a chain's segments, archives and start anchor",
        face="local",
        kind="access_decision_manifest",
        anchor="cache",
        path="access-decisions/{key}.manifest.json",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-decision-archive",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_decision_archive (athenaeum#4171): compressed segments past a bound; identifiers only",
        face="local",
        kind="access_decision_archive",
        anchor="cache",
        path="access-decision-archive/{key}.jsonl.gz",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="access-ledger-archive-lock",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_ledger_archive_lock (athenaeum#4171): one archiving process at a time",
        face="local",
        kind="access_ledger_archive_lock",
        anchor="cache",
        path="access-ledger-archive.lock",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-decision-log",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_decision_log (athenaeum#3291): the hash-chained "
        "access decision log, one file per chain; identifiers only, no content",
        face="local",
        kind="access_decision_log",
        anchor="cache",
        path="access-decisions/{key}.jsonl",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="status-corpus",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="storage.local kind status_corpus (athenaeum#4255): counts from the last "
        "walk of the wiki pages and when it ran; no page name and no content",
        face="local",
        kind="status_corpus",
        anchor="cache",
        path="status-corpus-{key}.json",
        private=True,
    ),
    ArtifactDeclaration(
        name="place-counts",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind place_counts (athenaeum#4304): the most files each "
        "folder of a store has held and since when it holds fewer; folder paths, counts "
        "and, for raw/ and the intake folders, a digest of each file name there or "
        "missing, with times (athenaeum#4412); no file name and no content",
        face="local",
        kind="place_counts",
        anchor="cache",
        path="place-counts-{key}.json",
        private=True,
    ),
    ArtifactDeclaration(
        name="unused-records",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind unused_records (athenaeum#4516): when `athenaeum "
        "privacy prune` first found each private record with nothing pointing to it, and the "
        "private folders that held files; record ids, times and folder names, no value",
        face="local",
        kind="unused_records",
        anchor="cache",
        path="unused-records-{key}.json",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-decision-head",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_decision_head (athenaeum#3291): the newest "
        "row's seq and hash per chain; no content",
        face="local",
        kind="access_decision_head",
        anchor="cache",
        path="access-decisions/{key}.head.json",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-decision-cursor",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_decision_cursor (athenaeum#4160): the seq, byte "
        "offset and hash of the last unsealed row checked, per chain; no content",
        face="local",
        kind="access_decision_cursor",
        anchor="cache",
        path="access-decisions/{key}.cursor.json",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-decision-removed",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_decision_removed (athenaeum#4199): the bytes a "
        "repair took out of a torn decision log; a cut-off row can hold a principal id",
        face="local",
        kind="access_decision_removed",
        anchor="cache",
        path="access-decisions/{key}.removed",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="access-notices",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_notices (athenaeum#3304): the one-time access "
        "notices this install has shown, notice key to time shown; no content",
        face="local",
        kind="access_notices",
        anchor="cache",
        path="access-notices.json",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-decision-lock",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_decision_lock (athenaeum#3291)",
        face="local",
        kind="access_decision_lock",
        anchor="cache",
        path="access-decisions.lock",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-break-glass",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_break_glass (athenaeum#3298): the emergency "
        "read grants, with principal ids, store names and times; no reason text",
        face="local",
        kind="access_break_glass",
        anchor="cache",
        path="access-break-glass.json",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="access-break-glass-reason",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_break_glass_reason (athenaeum#3298): the "
        "reason text of one break-glass grant, kept outside the decision log",
        face="local",
        kind="access_break_glass_reason",
        anchor="cache",
        path="access-break-glass-reasons/{key}.json",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="access-xqueue",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_xqueue (athenaeum#3302): the cross-store "
        "question queue, one object per store pair; opaque page references, no content",
        face="local",
        kind="access_xqueue",
        anchor="cache",
        path="access-xqueue",
        shape="dir",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="view-privacy-audit",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind view_privacy_audit (athenaeum#3522): what screening "
        "each directory-view write would have done, until athenaeum#3225 applies it",
        face="local",
        kind="view_privacy_audit",
        anchor="cache",
        path="view-privacy-audit.jsonl",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="privacy-holds",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind privacy_holds (athenaeum#4002): the page writes held "
        "because they had a value nobody cleared; pages, rules and counts, never a value",
        face="local",
        kind="privacy_holds",
        anchor="cache",
        path="privacy-holds.jsonl",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="privacy-held",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind privacy_held (athenaeum#4002): what was held, "
        "as keyed hashes of what decided it, so that it is tried again when that changes",
        face="local",
        kind="privacy_held",
        anchor="cache",
        path="privacy-held.jsonl",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="erasure-key",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="erasure.py ERASURE_KEY_FILENAME",
        face="local",
        kind="erasure_key",
        anchor="cache",
        path="_erasure_hmac_key",
        private=True,
        owners=(
            "erasure.py:ERASURE_KEY_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="config-env",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind config_env",
        face="local",
        kind="config_env",
        anchor="cache",
        path="config.env",
        private=True,
    ),
    ArtifactDeclaration(
        name="install-key",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind install_key (athenaeum#3290): the installation's "
        "Ed25519 seed, created once by exclusive create; never in a store",
        face="local",
        kind="install_key",
        anchor="cache",
        path="install-key",
        private=True,
    ),
    ArtifactDeclaration(
        name="install-key-ledger",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind install_key_ledger (athenaeum#3290): rotation and "
        "revocation records (public keys and signatures only)",
        face="local",
        kind="install_key_ledger",
        anchor="cache",
        path="install-key-ledger.jsonl",
        private=True,
    ),
    ArtifactDeclaration(
        name="wiki-dedupe-embeddings",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="wiki_dedupe.py WIKI_EMBED_CACHE_NAME",
        face="local",
        kind="wiki_dedupe_embeddings",
        anchor="cache",
        path="wiki-dedupe-embeddings.sqlite",
        private=False,
        owners=(
            "wiki_dedupe.py:WIKI_EMBED_CACHE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="name-embeddings",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="storage.local kind name_embeddings (athenaeum#4190): vectors of "
        "page names keyed by hash, rebuilt when missing",
        face="local",
        kind="name_embeddings",
        anchor="cache",
        path="name-embeddings.sqlite",
        private=True,
    ),
    ArtifactDeclaration(
        name="contact-index",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="storage.local kind contact_index",
        face="local",
        kind="contact_index",
        anchor="cache",
        path="contact-index",
        shape="dir",
        private=True,
    ),
    ArtifactDeclaration(
        name="entity-index",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="storage.local kind entity_index",
        face="local",
        kind="entity_index",
        anchor="cache",
        path="entity-index",
        shape="dir",
        private=True,
    ),
    ArtifactDeclaration(
        name="spend-ledger-lock",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind spend_ledger_lock (athenaeum#4188): held around the "
        "once-per-batch check and append on the spend ledger",
        face="local",
        kind="spend_ledger_lock",
        anchor="cache",
        path="spend.jsonl.lock",
        private=False,
    ),
    ArtifactDeclaration(
        name="fts5-build-lock",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind fts5_build_lock (athenaeum#4418)",
        face="local",
        kind="fts5_build_lock",
        anchor="cache",
        path=".fts5-build.lock",
        private=True,
    ),
    ArtifactDeclaration(
        name="vector-write-lock",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind vector_write_lock",
        face="local",
        kind="vector_write_lock",
        anchor="cache",
        path=".vector-write.lock",
        private=True,
    ),
    ArtifactDeclaration(
        name="install-key-lock",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind install_key_lock (athenaeum#3290)",
        face="local",
        kind="install_key_lock",
        anchor="cache",
        path="install-key.lock",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-writer-seq",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_writer_seq (athenaeum#3300): the per-(installation, store) writer counter of signed records; no content",
        face="local",
        kind="access_writer_seq",
        anchor="cache",
        path="access-writer-seq.json",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-writer-seq-lock",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_writer_seq_lock (athenaeum#3300)",
        face="local",
        kind="access_writer_seq_lock",
        anchor="cache",
        path="access-writer-seq.lock",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-arrival-ledger",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_arrival_ledger (athenaeum#3300): what this install saw arrive in a held store: one envelope row per verdict, no item text",
        face="local",
        kind="access_arrival_ledger",
        anchor="cache",
        path="access-arrival.jsonl",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-arrival-cores",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_arrival_cores (athenaeum#3300): signed cores retained under access.arrival.raw_retention (public keys and signatures only)",
        face="local",
        kind="access_arrival_cores",
        anchor="cache",
        path="access-arrival-cores.jsonl",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-arrival-lock",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_arrival_lock (athenaeum#3300)",
        face="local",
        kind="access_arrival_lock",
        anchor="cache",
        path="access-arrival.lock",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-declaration-pins",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_declaration_pins (athenaeum#3300): the store declaration this install trusts for each surface (a pin)",
        face="local",
        kind="access_declaration_pins",
        anchor="cache",
        path="access-declaration-pins.json",
        private=True,
    ),
    ArtifactDeclaration(
        name="access-declaration-arrivals",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind access_declaration_arrivals (athenaeum#3300): digests of store declarations that arrived by sync",
        face="local",
        kind="access_declaration_arrivals",
        anchor="cache",
        path="access-declaration-arrivals.jsonl",
        private=True,
    ),
    ArtifactDeclaration(
        name="writers-first-seen",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind writers_first_seen (athenaeum#3301): the first sighting "
        "of each writer fingerprint per shared store, with its self-given label",
        face="local",
        kind="writers_first_seen",
        anchor="cache",
        path="writers-first-seen.json",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="writers-clone-ledger",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind writers_clone_ledger (athenaeum#3301): the content "
        "digest first seen under each (store, fingerprint, writer_seq) and the clone flags",
        face="local",
        kind="writers_clone_ledger",
        anchor="cache",
        path="writers-clone-ledger.jsonl",
        private=True,
    ),
    ArtifactDeclaration(
        name="writers-lock",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage.local kind writers_lock (athenaeum#3301)",
        face="local",
        kind="writers_lock",
        anchor="cache",
        path="writers.lock",
        private=True,
    ),
    ArtifactDeclaration(
        name="note-cards",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="stricter_note.py NoteGuard._records, storage.local kind note_cards (athenaeum#4490) — which card each note still waiting in raw/ has: one <digest of its full path>.json with the card id, a digest and length of the note, and the questions about it. No text of a note but its own questions",
        face="local",
        kind="note_cards",
        anchor="cache",
        path="note-cards",
        shape="dir",
        private=True,
    ),
    ArtifactDeclaration(
        name="raw-screened-ledger",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="raw_screening.py LEDGER_DIRNAME",
        face="local",
        kind="raw_screened",
        anchor="cache",
        path="raw-screened",
        shape="dir",
        private=True,
        owners=(
            "raw_screening.py:LEDGER_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="batch-reservations-ledger",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="spend.py RESERVATION_LEDGER_FILENAME",
        face="local",
        kind="batch_reservations",
        anchor="cache",
        path="batch_reservations.jsonl",
        private=False,
        owners=(
            "spend.py:RESERVATION_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="batch-reconcile-ledger",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="batch_state.py RECONCILE_LEDGER_FILENAME",
        face="local",
        kind="batch_reconcile",
        anchor="cache",
        path="batch_reconcile.jsonl",
        private=False,
        owners=(
            "batch_state.py:RECONCILE_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="run-summary-ledger",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="run_summary_log.py RUN_SUMMARY_LEDGER_FILENAME",
        face="local",
        kind="run_summary",
        anchor="cache",
        path="run_summary.jsonl",
        private=False,
        owners=(
            "run_summary_log.py:RUN_SUMMARY_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="vector-failures",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="hook_status.py _VECTOR_FAILURES_FILENAME",
        face="local",
        kind="vector_failures",
        anchor="cache",
        path="vector-failures.json",
        private=False,
        owners=(
            "hook_status.py:_VECTOR_FAILURES_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="hook-degradation-ledger",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="hook_status.py _DEGRADATION_FILENAME",
        face="local",
        kind="hook_degradation",
        anchor="cache",
        path="hook_degradation.jsonl",
        private=True,
        owners=(
            "hook_status.py:_DEGRADATION_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="witness-hook-errors-ledger",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="witness_readout.py HOOK_ERROR_FILENAME",
        face="local",
        kind="witness_hook_errors",
        anchor="cache",
        path="witness_hook_errors.jsonl",
        private=True,
        owners=(
            "witness_readout.py:HOOK_ERROR_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="failed-comparisons-state",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="wiki_dedupe.py FAILED_COMPARISONS_FILENAME",
        face="local",
        kind="failed_comparisons",
        anchor="cache",
        path="failed-comparisons.json",
        private=False,
        owners=(
            "wiki_dedupe.py:FAILED_COMPARISONS_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="pending-batches-state",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="batch_state.py _STORE_NAME",
        face="local",
        kind="pending_batches",
        anchor="cache",
        path="pending_batches.json",
        private=True,
        owners=(
            "batch_state.py:_STORE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="decision-notify-state",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="decision_notify.py STATE_FILENAME",
        face="local",
        kind="decision_notify_state",
        anchor="cache",
        path="decision-notify-state.json",
        private=False,
        owners=(
            "decision_notify.py:STATE_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="push-failure-state",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="push_state.py STATE_NAME",
        face="local",
        kind="push_failure_state",
        anchor="cache",
        path="push_failure_state.json",
        private=True,
        owners=(
            "push_state.py:STATE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="recovery-yield-state",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="recovery_yield.py STATE_NAME",
        face="local",
        kind="recovery_yield_state",
        anchor="cache",
        path="recovery_yield_state.json",
        private=False,
        owners=(
            "recovery_yield.py:STATE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="import-memory-state",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="_cmd_import_memory.py STATE_FILENAME",
        face="local",
        kind="import_memory_state",
        anchor="cache",
        path="import_memory_state.json",
        private=True,
        owners=(
            "_cmd_import_memory.py:STATE_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="full-rebuild-marker",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="index_rebuild_marker.py MARKER_NAME",
        face="local",
        kind="full_rebuild_marker",
        anchor="cache",
        path="full-rebuild-required.json",
        private=True,
        owners=(
            "index_rebuild_marker.py:MARKER_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="index-refresh-owed",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="index_refresh_owed.py MARK_NAME",
        face="local",
        kind="index_refresh_owed",
        anchor="cache",
        path="index-refresh-owed.json",
        private=True,
        owners=(
            "index_refresh_owed.py:MARK_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="full-compile-stamp",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="librarian.py FULL_COMPILE_STAMP_NAME",
        face="local",
        kind="full_compile_stamp",
        anchor="cache",
        path="full-compile-stamp.json",
        private=False,
        owners=(
            "librarian.py:FULL_COMPILE_STAMP_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="relevance-class-cache",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="relevance_classify.py CLASS_CACHE_NAME",
        face="local",
        kind="relevance_class_cache",
        anchor="cache",
        path="relevance_class_cache.json",
        private=False,
        owners=(
            "relevance_classify.py:CLASS_CACHE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="answer-pass-stamp",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="librarian.py ANSWER_PASS_STAMP_NAME",
        face="local",
        kind="answer_pass_stamp",
        anchor="cache",
        path="answer-pass-stamp.json",
        private=False,
        owners=(
            "librarian.py:ANSWER_PASS_STAMP_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="reasoning-trigger-stamp",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="librarian.py REASONING_TRIGGER_STAMP_NAME",
        face="local",
        kind="reasoning_trigger_stamp",
        anchor="cache",
        path="reasoning-trigger-stamp.json",
        private=False,
        owners=(
            "librarian.py:REASONING_TRIGGER_STAMP_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="signal-mining-progress",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="signal_mining.py PROGRESS_STATE_NAME",
        face="local",
        kind="signal_mining_progress",
        anchor="cache",
        path="signal-mining-progress.json",
        private=False,
        owners=(
            "signal_mining.py:PROGRESS_STATE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="spend-limit-notice",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="_cmd_index.py SPEND_LIMIT_NOTICE_STAMP_NAME",
        face="local",
        kind="spend_limit_notice",
        anchor="cache",
        path="spend-limit-notice.json",
        private=False,
        owners=(
            "_cmd_index.py:SPEND_LIMIT_NOTICE_STAMP_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="repair-debt-counters",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="unfold.py REPAIR_DEBT_COUNTERS_NAME",
        face="local",
        kind="repair_debt_counters",
        anchor="cache",
        path="repair_debt_counters.json",
        private=True,
        owners=(
            "unfold.py:REPAIR_DEBT_COUNTERS_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="topics-trace",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="_cmd_viewer.py TOPICS_TRACE_FILENAME",
        face="local",
        kind="topics_trace",
        anchor="cache",
        path="_last_turn_topics.jsonl",
        private=True,
        personal_data=True,
        owners=(
            "_cmd_viewer.py:TOPICS_TRACE_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="adapter-provenance-records",
        persistence_class="operational",
        operational_scope="store-durable",
        location="knowledge root",
        source_ref="adapter_provenance.py PROVENANCE_LEDGER_FILENAME '_adapter_provenance_records.jsonl' (issue athenaeum#3477) — the join from a page uid to the raw record it came from. The module unlinks the raw record once it is consumed, \"so after that the join is gone for good\", so nothing can rebuild this ledger from raw frontmatter: it is store content, not a cache. In its store's ledgers namespace (moved from the cache dir by athenaeum#3662; its old file is the adapter-provenance-records-legacy row)",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_adapter_provenance_records.jsonl",
        owners=(
            "adapter_provenance.py:PROVENANCE_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="adapter-provenance-records-legacy",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage/local.py _LEGACY_LEDGER_KINDS (issue athenaeum#3662) — where adapter-provenance-records sat before it moved into the store. No writer uses it: `athenaeum storage migrate` (sweep_provenance_redaction_migrate.py) reads it, appends to the store ledger the rows it lacks, verifies them and deletes the file",
        face="local",
        kind="legacy_adapter_provenance",
        anchor="cache",
        path="_adapter_provenance_records.jsonl",
        private=False,
    ),
    ArtifactDeclaration(
        name="redaction-ledger",
        persistence_class="operational",
        operational_scope="store-durable",
        location="knowledge root",
        source_ref="erasure.py REDACTION_LEDGER_FILENAME '_redaction_ledger.jsonl' (issue athenaeum#3477) — the only record that an erasure happened (that, why, opaque subject reference and an HMAC content hash; never what), and nothing rebuilds it afterwards: store content, written through the store's ledgers namespace. athenaeum#3662 retired the ``machine`` location that kept it in the cache dir; its old file is the redaction-ledger-legacy row",
        face="store",
        namespace="ledgers",
        anchor="knowledge-root",
        path="wiki/_redaction_ledger.jsonl",
        owners=(
            "erasure.py:REDACTION_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="redaction-ledger-legacy",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage/local.py _LEGACY_LEDGER_KINDS (issue athenaeum#3662) — where redaction-ledger sat under ``erasure.redaction_ledger: machine`` (or before athenaeum#3477) until it moved into the store. No writer uses it: `athenaeum storage migrate` (sweep_provenance_redaction_migrate.py) reads it, appends to the store ledger the rows it lacks, verifies them and deletes the file",
        face="local",
        kind="legacy_redaction_ledger",
        anchor="cache",
        path="_redaction_ledger.jsonl",
        private=False,
    ),
    ArtifactDeclaration(
        name="store-intake-dispatch-ledger",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="store_intake_dispatch.py DISPATCH_LEDGER_FILENAME",
        face="local",
        kind="store_intake_dispatch",
        anchor="cache",
        path="_store_intake_dispatch.jsonl",
        owners=(
            "store_intake_dispatch.py:DISPATCH_LEDGER_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="pii-hazard-shadow-ledger",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="pii_hazard_classifier.py LEDGER_DIRNAME",
        face="local",
        kind="pii_hazard_shadow",
        anchor="cache",
        path="pii_hazard_shadow",
        shape="dir",
        private=True,
        personal_data=True,
        owners=(
            "pii_hazard_classifier.py:LEDGER_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="hook-notice-markers",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="hook_status.py _NOTICE_SHOWN_DIRNAME",
        face="local",
        kind="hook_notice_shown",
        anchor="cache",
        path="hook_notice_shown",
        shape="dir",
        owners=(
            "hook_status.py:_NOTICE_SHOWN_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="live-session-markers",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="live_session_guard.py MARKER_DIRNAME",
        face="local",
        kind="live_session_markers",
        anchor="cache",
        path="live-session-markers",
        shape="dir",
        private=True,
        owners=(
            "live_session_guard.py:MARKER_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="storage-move-records",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage_move.py MOVE_RECORD_DIR_NAME",
        face="local",
        kind="storage_moves",
        anchor="cache",
        path="storage_moves",
        shape="dir",
        private=True,
        owners=(
            "storage_move.py:MOVE_RECORD_DIR_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="undo-area",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="storage/undo.py UNDO_DIRNAME",
        face="local",
        kind="undo_area",
        anchor="cache",
        path="undo",
        shape="dir",
        private=True,
        owners=(
            "storage/undo.py:UNDO_DIRNAME",
        ),
    ),
    ArtifactDeclaration(
        name="run-lockfile",
        persistence_class="operational",
        operational_scope="machine-local",
        location="knowledge root",
        source_ref="storage/runlock.py LOCKFILE_NAME",
        face="local",
        kind=None,
        kind_pending="lock file at the knowledge root; the lock accessor needs a store-side anchor first",
        anchor="knowledge-root",
        path=".athenaeum.lock",
        owners=(
            "storage/runlock.py:LOCKFILE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="quiesce-marker",
        persistence_class="operational",
        operational_scope="machine-local",
        location="knowledge root",
        source_ref="quiesce.py QUIESCE_FILENAME",
        face="local",
        kind="quiesce_marker",
        anchor="knowledge-root",
        path=".athenaeum-quiesce",
        owners=(
            "quiesce.py:QUIESCE_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="body-email-index",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="registry.py BODY_EMAIL_INDEX_NAME (issue athenaeum#3477) — an unsalted sha256 of every address found in a wiki page body, recomputed from those pages by ``athenaeum registry`` on each machine. A dictionary attack on it gains nothing over reading the pages, but a world-readable file inside the store would still hand them out, so it is a private cache file, never written at the knowledge root. One file per knowledge root (athenaeum#4046)",
        face="local",
        kind="body_email_index",
        anchor="cache",
        path="registry-body-emails-{key}.json",
        private=True,
        personal_data=True,
        names=("registry-body-emails-",),
    ),
    ArtifactDeclaration(
        name="body-email-index-retry",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="the time a run last failed to save a knowledge root's body-address "
        "index (athenaeum#4046); no content",
        face="local",
        kind="body_email_index_retry",
        anchor="cache",
        path="registry-body-emails-{key}.retry.json",
        private=True,
    ),
    ArtifactDeclaration(
        name="body-email-index-unkeyed",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="the body-address index as it was before athenaeum#4046, one file for every knowledge root. It holds the same address hashes. Only its presence is read; athenaeum registry empties it",
        face="local",
        kind="body_email_index_unkeyed",
        anchor="cache",
        path="registry-body-emails.json",
        private=True,
        personal_data=True,
        owners=(
            "registry.py:BODY_EMAIL_INDEX_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="push-used-scoring-sample",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir (push_used_scoring/ subdirectory)",
        source_ref="push_used_scoring.py default_sample_output_path (issue athenaeum#3477) — the worksheet of sampled pushed pages an operator labels by hand; session and push ids with the page sample. Recomputed by the sampling command. Under the cache directory, never the working tree",
        face="local",
        kind=None,
        kind_pending="derived report directory; no storage.local kind registered for the push_used_scoring subdirectory",
        anchor="cache",
        path="push_used_scoring/sample-for-labelling.jsonl",
        private=True,
        personal_data=True,
    ),
    ArtifactDeclaration(
        name="push-used-scoring-report",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir (push_used_scoring/ subdirectory)",
        source_ref="push_used_scoring.py default_score_output_path (issue athenaeum#3477) — the score report computed from the labelled worksheet; recomputed by the scoring command. Under the cache directory, never the working tree",
        face="local",
        kind=None,
        kind_pending="derived report directory; no storage.local kind registered for the push_used_scoring subdirectory",
        anchor="cache",
        path="push_used_scoring/score-report.json",
    ),
    ArtifactDeclaration(
        name="stopwords-cache",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="context.py _STOPWORDS_CACHE_FILE (issue athenaeum#3477) — the canonical stopword list, cached once per session by the shell hook (session-start-recall.sh) from `athenaeum stopwords`; no Python writer. Recomputable",
        face="local",
        kind="stopwords_cache",
        anchor="cache",
        path="stopwords.txt",
        owners=("context.py:_STOPWORDS_CACHE_FILE",),
    ),
    ArtifactDeclaration(
        name="rebuild-log",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="claude_code_lifecycle.py Rebuild (issue athenaeum#3361) — the rebuild worker's append-only run log",
        face="local",
        kind="rebuild_log",
        anchor="cache",
        path="rebuild.log",
        private=False,
    ),
    ArtifactDeclaration(
        name="rebuild-log-previous",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="claude_code_lifecycle.py Rebuild (issue athenaeum#3361) — the rebuild log as it was before its last size rotation",
        face="local",
        kind="rebuild_log_previous",
        anchor="cache",
        path="rebuild.log.1",
        private=False,
    ),
    ArtifactDeclaration(
        name="rebuild-stamp",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="claude_code_lifecycle.py Rebuild (issue athenaeum#3361) — written after a clean rebuild; its mtime is the change gate's last successful build",
        face="local",
        kind="rebuild_stamp",
        anchor="cache",
        path="rebuild.stamp",
        private=False,
    ),
    ArtifactDeclaration(
        name="rebuild-lock",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="claude_code_lifecycle.py Rebuild (issue athenaeum#3361) — the rebuild worker's single-flight lock (pid and pgid files)",
        face="local",
        kind="rebuild_lock",
        anchor="cache",
        path="rebuild.lock",
        shape="dir",
        private=False,
    ),
    ArtifactDeclaration(
        name="decision-notify-config",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home config dir",
        source_ref="decision_notify.py NOTIFY_CONFIG_FILENAME",
        face="local",
        kind="notify_config",
        anchor="home",
        path="athenaeum/notify.yaml",
        names=("notify.yaml",),
        owners=(
            "decision_notify.py:NOTIFY_CONFIG_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="contact-attribution-calibration",
        persistence_class="source",
        operational_scope=None,
        location="package data",
        source_ref="pii_attribution.py CALIBRATION_RECORD_FILENAME",
        face="local",
        kind=None,
        kind_pending="package data read through importlib.resources; storage.local.resource is not a kind",
        anchor="package",
        path="contact_attribution.yaml",
        owners=(
            "pii_attribution.py:CALIBRATION_RECORD_FILENAME",
        ),
    ),
    ArtifactDeclaration(
        name="remote-instructions-template",
        persistence_class="source",
        operational_scope=None,
        location="package data",
        source_ref="mcp_server.py REMOTE_INSTRUCTIONS_TEMPLATE_NAME",
        face="local",
        kind=None,
        kind_pending="package data read through importlib.resources; storage.local.resource is not a kind",
        anchor="package",
        path="remote_server_instructions.md",
        owners=(
            "mcp_server.py:REMOTE_INSTRUCTIONS_TEMPLATE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="remote-recall-lead-template",
        persistence_class="source",
        operational_scope=None,
        location="package data",
        source_ref="mcp_server.py REMOTE_RECALL_LEAD_TEMPLATE_NAME",
        face="local",
        kind=None,
        kind_pending="package data read through importlib.resources; storage.local.resource is not a kind",
        anchor="package",
        path="remote_recall_lead.md",
        owners=(
            "mcp_server.py:REMOTE_RECALL_LEAD_TEMPLATE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="recall-overflow-template",
        persistence_class="source",
        operational_scope=None,
        location="package data",
        source_ref="recall_overflow.py OVERFLOW_TEMPLATE_NAME",
        face="local",
        kind=None,
        kind_pending="package data read through importlib.resources; storage.local.resource is not a kind",
        anchor="package",
        path="recall_overflow_breadcrumb.md",
        owners=(
            "recall_overflow.py:OVERFLOW_TEMPLATE_NAME",
        ),
    ),
    ArtifactDeclaration(
        name="recall-unmatched-names-template",
        persistence_class="source",
        operational_scope=None,
        location="package data",
        source_ref="recall_overflow.py UNMATCHED_NAMES_TEMPLATE_NAME",
        face="local",
        kind=None,
        kind_pending="package data read through importlib.resources; storage.local.resource is not a kind",
        anchor="package",
        path="recall_unmatched_names_breadcrumb.md",
        owners=(
            "recall_overflow.py:UNMATCHED_NAMES_TEMPLATE_NAME",
        ),
    ),
    # --- athenaeum#3518: files the local face reaches that had no row ------------------
    ArtifactDeclaration(
        name="context-seen-markers",
        persistence_class="operational",
        operational_scope="machine-local",
        location="cache dir",
        source_ref="context.py context-seen-<session>.txt (athenaeum#3518)",
        face="local",
        kind="context_seen",
        anchor="cache",
        path="context-seen-{key}.txt",
        names=("context-seen-",),
    ),
    ArtifactDeclaration(
        name="subject-population-reports",
        persistence_class="derived",
        operational_scope=None,
        location="cache dir",
        source_ref="_cmd_subject_population.py 1944/subject-population-<UTC ts>.jsonl (athenaeum#3518)",
        face="local",
        kind="subject_population_reports",
        anchor="cache",
        path="1944/subject-population-{key}.jsonl",
        names=("1944", "subject-population-"),
    ),
    ArtifactDeclaration(
        name="schedule-launchd-plist",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home dir",
        source_ref="schedule.py _launchd_plist_path (athenaeum#3518); embeds an API key, so 0600",
        face="local",
        kind="schedule_launchd_plist",
        anchor="home",
        path="Library/LaunchAgents/com.athenaeum.run.plist",
        private=True,
    ),
    ArtifactDeclaration(
        name="schedule-launchd-log",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home dir",
        source_ref="schedule.py _launchd_log_path (athenaeum#3518)",
        face="local",
        kind="schedule_launchd_log",
        anchor="home",
        path="Library/Logs/athenaeum-run.log",
    ),
    ArtifactDeclaration(
        name="schedule-systemd-service",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home dir",
        source_ref=(
            "schedule.py _systemd_service_path (athenaeum#3518): hard-codes ~/.config and "
            "ignores XDG_CONFIG_HOME; embeds an API key, so 0600"
        ),
        face="local",
        kind="schedule_systemd_service",
        anchor="home",
        path=".config/systemd/user/athenaeum-run.service",
        private=True,
    ),
    ArtifactDeclaration(
        name="schedule-systemd-timer",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home dir",
        source_ref=(
            "schedule.py _systemd_timer_path (athenaeum#3518): hard-codes ~/.config and "
            "ignores XDG_CONFIG_HOME"
        ),
        face="local",
        kind="schedule_systemd_timer",
        anchor="home",
        path=".config/systemd/user/athenaeum-run.timer",
    ),
    ArtifactDeclaration(
        name="schedule-systemd-stamp",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home dir",
        source_ref=(
            "schedule.py _systemd_timer_stamp_path (athenaeum#3518): under XDG_DATA_HOME "
            "(~/.local/share by default); the path is relative to that directory"
        ),
        face="local",
        kind="schedule_systemd_stamp",
        anchor="home",
        path="systemd/timers/stamp-athenaeum-run.timer",
    ),
    ArtifactDeclaration(
        name="schedule-state-dir",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home dir",
        source_ref=(
            "schedule.py _state_log_path parent (athenaeum#3518): hard-codes ~/.local/state "
            "and ignores XDG_STATE_HOME"
        ),
        face="local",
        kind="schedule_state_dir",
        anchor="home",
        path=".local/state/athenaeum",
        shape="dir",
        names=(".local/state/athenaeum",),
    ),
    ArtifactDeclaration(
        name="schedule-run-log",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home dir",
        source_ref="schedule.py _state_log_path (athenaeum#3518)",
        face="local",
        kind="schedule_run_log",
        anchor="home",
        path=".local/state/athenaeum/schedule-run.log",
    ),
    ArtifactDeclaration(
        name="schedule-no-prior-crontab-marker",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home dir",
        source_ref="schedule.py _NO_PRIOR_CRONTAB_MARKER (athenaeum#3518)",
        face="local",
        kind="schedule_no_prior_crontab",
        anchor="home",
        path=".local/state/athenaeum/schedule-no-prior-crontab",
    ),
    ArtifactDeclaration(
        name="schedule-interval-launchd-plist",
        persistence_class="operational",
        private=True,
        operational_scope="machine-local",
        location="home dir",
        source_ref="schedule_interval.py (athenaeum#4163)",
        face="local",
        kind="schedule_interval_launchd_plist",
        anchor="home",
        path="Library/LaunchAgents/{key}.plist",
    ),
    ArtifactDeclaration(
        name="schedule-interval-launchd-log",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home dir",
        source_ref="schedule_interval.py (athenaeum#4163)",
        face="local",
        kind="schedule_interval_launchd_log",
        anchor="home",
        path="Library/Logs/athenaeum-ingest.log",
    ),
    ArtifactDeclaration(
        name="schedule-interval-systemd-service",
        persistence_class="operational",
        private=True,
        operational_scope="machine-local",
        location="home dir",
        source_ref="schedule_interval.py (athenaeum#4163)",
        face="local",
        kind="schedule_interval_systemd_service",
        anchor="home",
        path=".config/systemd/user/{key}.service",
    ),
    ArtifactDeclaration(
        name="schedule-interval-systemd-timer",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home dir",
        source_ref="schedule_interval.py (athenaeum#4163)",
        face="local",
        kind="schedule_interval_systemd_timer",
        anchor="home",
        path=".config/systemd/user/{key}.timer",
    ),
    ArtifactDeclaration(
        name="schedule-interval-log",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home dir",
        source_ref="schedule_interval.py (athenaeum#4163)",
        face="local",
        kind="schedule_interval_log",
        anchor="home",
        path=".local/state/athenaeum/schedule-interval.log",
    ),
    ArtifactDeclaration(
        name="schedule-interval-record",
        persistence_class="operational",
        operational_scope="machine-local",
        location="home dir",
        source_ref="schedule_interval.py (athenaeum#4163)",
        face="local",
        kind="schedule_interval_record",
        anchor="home",
        path=".local/state/athenaeum/schedule-interval.json",
    ),
    ArtifactDeclaration(
        name="service-units-launchd",
        persistence_class="source",
        operational_scope=None,
        location="home dir",
        source_ref="doctor.py check_service_unit_flags; the user's own launchd units, read only",
        face="local",
        kind="service_units_launchd",
        anchor="home",
        path="Library/LaunchAgents",
        shape="dir",
        names=("Library/LaunchAgents",),
    ),
    ArtifactDeclaration(
        name="service-units-systemd",
        persistence_class="source",
        operational_scope=None,
        location="home dir",
        source_ref="doctor.py check_service_unit_flags; the user's own systemd units, read only",
        face="local",
        kind="service_units_systemd",
        anchor="home",
        path=".config/systemd/user",
        shape="dir",
        names=(".config/systemd/user",),
    ),
    ArtifactDeclaration(
        name="claude-projects-tree",
        persistence_class="source",
        operational_scope=None,
        location="Claude Code config dir",
        source_ref="transcript_verify.py default_projects_root (athenaeum#3518); read only",
        face="local",
        kind="claude_projects",
        anchor="home",
        path="projects",
        shape="dir",
    ),
    ArtifactDeclaration(
        name="claude-config-dir",
        persistence_class="source",
        operational_scope=None,
        location="Claude Code config dir",
        source_ref="_cmd_doctor.py reads .claude.json beside the projects tree (athenaeum#3518); read only",
        face="local",
        kind="claude_settings",
        anchor="home",
        path="",
        shape="dir",
    ),
)
