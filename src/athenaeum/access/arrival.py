# SPDX-License-Identifier: Apache-2.0
"""Signing on write and checking on arrival in a separately held store (athenaeum#3300).

Access epic athenaeum#3282, design note ``docs/design/access.md`` section 9.

A store is *separately held* when its block in the local ``access:`` policy says
``held: true``. Nothing here changes behaviour for any other store, or for an install
with no ``access:`` block.

**Signing.** :func:`sign_record` builds the ``signed`` block the stamper
(:mod:`athenaeum.access.source`) adds to a held store's source label. Its *core* is
``store_id``, ``signed_at``, ``content_digest``, the full installation fingerprint,
``writer_seq`` and ``request_id``; the signature is the installation key's over
:data:`RECORD_DOMAIN` plus the canonical JSON of the core
(:func:`athenaeum.access.install_key.sign` adds its own domain prefix first).
``writer_seq`` is a per-(installation, store) counter that rises on every signature and
lives in a machine-local state file.

**Arrival.** :func:`check_arrival` judges one item's text:

* ``quarantined``: no label, no ``signed`` block, a malformed block, a signature that does
  not verify, a public key that is not the one the fingerprint names, a core that
  disagrees with the label, a body that does not match ``content_digest``, or a ledger
  this install cannot read or write;
* ``refused``: the core names another store, or its ``request_id`` was already seen
  in this store at another path or with another ``content_digest`` (the same item seen
  again is idempotent);
* ``unrecognised``: the signature verifies but the resolver does not know the signing
  installation;
* ``accepted``: otherwise, carrying the person the resolver named.

Every verdict is written to the machine-local arrival ledger as an *envelope* row. The
envelope never touches the arriving file. No clock window is applied anywhere:
``signed_at`` is never compared with the present, and ``first_seen`` (the first time this
install saw a ``request_id`` in a store) is a record, not a limit.

**Citations.** :func:`verify_citation` keeps a citation of another person's statement only
when a retained signed core for the cited ``request_id`` verifies and its signer resolves
to the cited principal; otherwise the citation is downgraded to the page signer's
``agent-inference`` / ``declared``. Cores are retained only under
``access.arrival.raw_retention: keep-signed-cores``.

**The store declaration is not authority.** :func:`record_declaration_arrival` and
:func:`trusted_declaration` keep a machine-local pin of ``_store/access.yaml``: the bytes
this install itself holds, never a version that arrived by sync.

**Writers** (athenaeum#3301, :mod:`athenaeum.access.writers`). A validly signed item notes its
writer's first sighting and its ``(writer_seq, content_digest)`` for clone detection; a key
flagged as in use in two places makes the item ``unrecognised`` (``key-in-two-places``). The
default resolver of :func:`arrival_checker` knows the principals registry's installations,
this installation and the writers honoured through signed introductions in the store.

Layering: L3 (access). Imports the access source label, the install key, the writers
registry, the principals registry and policy, and :mod:`athenaeum.storage.local`.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from athenaeum.access import install_key, writers
from athenaeum.access.policy import PolicyError, load_policy
from athenaeum.access.source import read_label, verify_label
from athenaeum.access.vocab import AsserterKind, Authorship
from athenaeum.storage import local

_LOGGER = logging.getLogger(__name__)

__all__ = [
    "RAW_RETENTION_KEEP",
    "RECORD_DOMAIN",
    "ArrivalError",
    "ArrivalResult",
    "Verdict",
    "arrival_checker",
    "canonical_core",
    "check_arrival",
    "held",
    "load_cores",
    "next_writer_seq",
    "record_declaration_arrival",
    "rows",
    "sign_record",
    "trusted_declaration",
    "verify_citation",
]

#: Prefix of the bytes a record core is signed over (after the install key's own prefix).
RECORD_DOMAIN = b"athenaeum-record-core-v1\0"
#: The ``access.arrival.raw_retention`` value that keeps signed cores of accepted arrivals.
RAW_RETENTION_KEEP = "keep-signed-cores"

_SEQ_STATE = "access_writer_seq"
_SEQ_LOCK = "access_writer_seq_lock"
_LEDGER = "access_arrival_ledger"
_CORES = "access_arrival_cores"
_LOCK = "access_arrival_lock"
_PINS = "access_declaration_pins"
_ARRIVALS = "access_declaration_arrivals"

_CORE_KEYS = ("store_id", "signed_at", "content_digest", "fingerprint", "writer_seq", "request_id")
#: The core fields the label itself also carries; they must agree.
_LABEL_KEYS = ("store_id", "signed_at", "content_digest", "request_id")


class ArrivalError(Exception):
    """An arrival ledger or retained-core file cannot be read (fail closed)."""


class Verdict(str, Enum):
    """The closed set of arrival verdicts."""

    ACCEPTED = "accepted"
    QUARANTINED = "quarantined"
    REFUSED = "refused"
    UNRECOGNISED = "unrecognised"


@dataclass(frozen=True)
class ArrivalResult:
    """The verdict on one arriving item and the envelope row written for it."""

    verdict: Verdict
    reason: str
    #: The person the signing installation resolved to (``accepted`` only).
    person: str | None = None
    #: The envelope row recorded (``{}`` when the ledger could not be written).
    envelope: Mapping[str, Any] = field(default_factory=dict)

    @property
    def accepted(self) -> bool:
        return self.verdict is Verdict.ACCEPTED


#: ``fingerprint -> person id`` or ``None`` when the installation is not known.
Resolver = Callable[[str], str | None]


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def canonical_core(core: Mapping[str, Any]) -> bytes:
    """The bytes a core is signed over (after :data:`RECORD_DOMAIN`): sorted, compact JSON."""
    return json.dumps(dict(core), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


# -- signing on write ---------------------------------------------------------------


def next_writer_seq(store_id: str, *, cache_dir: Path | str | None = None) -> int:
    """The ``writer_seq`` the next signature in *store_id* would carry (1 on the first).

    Above the counter kept here and every number observed under this installation's key
    in the store. Read only: :func:`sign_record` is what advances the counter.
    """
    fp = install_key.installation_id(cache_dir)[1]
    current = local.state(_SEQ_STATE, cache_dir=cache_dir).get()
    return writers.next_writer_seq(
        [_seq_of(current.value if current is not None else None, fp, store_id)],
        writers.observed_seqs(store_id, fp, cache_dir=cache_dir),
    )


def _seq_of(doc: Any, fingerprint: str, store_id: str) -> int:
    entry = doc.get(fingerprint) if isinstance(doc, dict) else None
    value = entry.get(store_id) if isinstance(entry, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _as_doc(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def sign_record(
    label: Mapping[str, Any], *, cache_dir: Path | str | None = None
) -> dict[str, Any] | None:
    """The ``signed`` block for *label* (a held store's label), or ``None`` when unsigned.

    The core copies ``store_id``, ``signed_at``, ``content_digest`` and ``request_id`` from
    *label* and adds the installation's full fingerprint and the next ``writer_seq`` for
    (this installation, ``store_id``). The counter is advanced only after the signature
    succeeded, under a lock. A revoked key, an unreadable key ledger or an unwritable
    counter gives ``None`` and a logged warning: the item is then written unsigned, which a
    receiver quarantines. It never raises.
    """
    try:
        store_id = label["store_id"]
        with local.lock(_SEQ_LOCK, cache_dir=cache_dir):
            fp = install_key.installation_id(cache_dir)[1]
            pub = install_key.public_key(cache_dir)
            state = local.state(_SEQ_STATE, cache_dir=cache_dir)
            current = state.get()
            doc = _as_doc(current.value if current is not None else None)
            # Above every number remembered here and every one observed under this key in the
            # store, so a number is never reused (athenaeum#3301).
            seq = writers.next_writer_seq(
                [_seq_of(doc, fp, store_id)],
                writers.observed_seqs(store_id, fp, cache_dir=cache_dir),
            )
            core = {
                "store_id": store_id,
                "signed_at": label["signed_at"],
                "content_digest": label["content_digest"],
                "fingerprint": fp,
                "writer_seq": seq,
                "request_id": label["request_id"],
            }
            sig = install_key.sign(RECORD_DOMAIN + canonical_core(core), cache_dir)
            per_store = _as_doc(doc.get(fp))
            per_store[store_id] = seq
            state.put({**doc, fp: per_store}, expect=local.ANY)
    except (
        install_key.InstallKeyError,
        writers.WritersError,
        OSError,
        ValueError,
        KeyError,
        local.LocalRefusal,
    ) as exc:
        _LOGGER.warning(
            "raw item for a held store is written unsigned (%s): receivers will quarantine it",
            type(exc).__name__,
        )
        return None
    return {"core": core, "public_key": _b64(pub), "sig": _b64(sig)}


# -- checking on arrival ------------------------------------------------------------


def _signed_block(label: Mapping[str, Any]) -> tuple[dict[str, Any], bytes, bytes] | str:
    """``(core, public key, signature)`` of a label's ``signed`` block, or a reason string."""
    signed = label.get("signed")
    if signed is None:
        return "unsigned"
    if not isinstance(signed, Mapping):
        return "malformed-signed-block"
    core = signed.get("core")
    if not isinstance(core, Mapping) or set(core) != set(_CORE_KEYS):
        return "malformed-core"
    seq = core["writer_seq"]
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        return "malformed-core"
    if not all(isinstance(core[k], str) and core[k] for k in _CORE_KEYS if k != "writer_seq"):
        return "malformed-core"
    try:
        pub = base64.b64decode(str(signed["public_key"]), validate=True)
        sig = base64.b64decode(str(signed["sig"]), validate=True)
    except (KeyError, ValueError, binascii.Error):
        return "malformed-signed-block"
    return dict(core), pub, sig


def _signature_ok(core: Mapping[str, Any], pub: bytes, sig: bytes) -> bool:
    """Whether *pub* is the key named by ``core.fingerprint`` and *sig* signs the core."""
    return install_key.verify(core["fingerprint"], pub, RECORD_DOMAIN + canonical_core(core), sig)


def _inspect(text: str, jsonl: bool, store_id: str) -> tuple[Verdict, str, dict[str, Any] | None]:
    """The signature-level verdict on *text*: ``(verdict, reason, label)``.

    ``accepted`` here only means the signature, the label agreement and the digest hold and
    the core names *store_id*; the ledger and the resolver decide the rest.
    """
    label = read_label(text, jsonl=jsonl)
    if label is None:
        return Verdict.QUARANTINED, "no-label", None
    block = _signed_block(label)
    if isinstance(block, str):
        return Verdict.QUARANTINED, block, label
    core, pub, sig = block
    if not _signature_ok(core, pub, sig):
        return Verdict.QUARANTINED, "bad-signature", label
    if any(label.get(k) != core[k] for k in _LABEL_KEYS):
        return Verdict.QUARANTINED, "core-disagrees-with-label", label
    # The label's digest equals the core's (checked above), so this checks the body.
    if not verify_label(text, jsonl=jsonl):
        return Verdict.QUARANTINED, "digest-mismatch", label
    if core["store_id"] != store_id:
        return Verdict.REFUSED, "signed-for-another-store", label
    return Verdict.ACCEPTED, "signature-verified", label


def _read_rows(name: str, cache_dir: Path | str | None) -> list[dict[str, Any]]:
    try:
        return local.ledger(name, cache_dir=cache_dir).read()
    except (OSError, ValueError, local.LocalRefusal) as exc:
        raise ArrivalError(f"the {name} ledger cannot be read ({type(exc).__name__})") from exc


def rows(store_id: str, *, cache_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Every envelope row recorded for *store_id*, oldest first.

    Raises :class:`ArrivalError` when the ledger cannot be read: a caller that holds items
    out of compile must treat that as "everything held".
    """
    return [r for r in _read_rows(_LEDGER, cache_dir) if r.get("store_id") == store_id]


def held(
    store_id: str, path: str, *, cache_dir: Path | str | None = None
) -> tuple[str, str] | None:
    """``(verdict, reason)`` when the latest sighting of *path* in *store_id* is not accepted.

    ``None`` when the latest sighting was accepted or *path* was never checked. An
    unreadable ledger answers ``("quarantined", "ledger-unreadable")``.
    """
    try:
        mine = [r for r in rows(store_id, cache_dir=cache_dir) if r.get("path") == path]
    except ArrivalError:
        return Verdict.QUARANTINED.value, "ledger-unreadable"
    if not mine:
        return None
    last = mine[-1]
    verdict = str(last.get("verdict"))
    if verdict == Verdict.ACCEPTED.value:
        return None
    return verdict, str(last.get("reason"))


def check_arrival(
    text: str,
    *,
    jsonl: bool,
    store_id: str,
    path: str,
    blob: str | None = None,
    known: Resolver | None = None,
    cache_dir: Path | str | None = None,
    retain_cores: bool = False,
    clock: Callable[[], str] = _now,
) -> ArrivalResult:
    """Judge the arriving item *text* for *store_id* and record the envelope row.

    *known* maps an installation fingerprint to a person id (``None`` for an unknown
    installation); with no resolver every installation is unknown. *retain_cores* keeps
    the signed core of an accepted item (``raw_retention: keep-signed-cores``). Never
    raises: an unreadable or unwritable ledger is a ``quarantined`` verdict with reason
    ``ledger-unreadable`` or ``ledger-unwritable``, and no row.
    """
    try:
        with local.lock(_LOCK, cache_dir=cache_dir):
            return _check_locked(
                text, jsonl, store_id, path, blob, known, cache_dir, retain_cores, clock
            )
    except ArrivalError:
        return ArrivalResult(Verdict.QUARANTINED, "ledger-unreadable")
    except (OSError, ValueError, local.LocalRefusal) as exc:
        _LOGGER.warning("arrival of %s not recorded (%s)", path, type(exc).__name__)
        return ArrivalResult(Verdict.QUARANTINED, "ledger-unwritable")


def _check_locked(
    text: str,
    jsonl: bool,
    store_id: str,
    path: str,
    blob: str | None,
    known: Resolver | None,
    cache_dir: Path | str | None,
    retain_cores: bool,
    clock: Callable[[], str],
) -> ArrivalResult:
    verdict, reason, label = _inspect(text, jsonl, store_id)
    signed = label.get("signed") if label is not None else None
    core: dict[str, Any] = {}
    if verdict is not Verdict.QUARANTINED and isinstance(signed, Mapping):
        core = dict(signed["core"])
    prior = _read_rows(_LEDGER, cache_dir)
    person: str | None = None
    if verdict is Verdict.ACCEPTED:
        rid = core["request_id"]
        for row in prior:
            if (
                row.get("store_id") == store_id
                and row.get("request_id") == rid
                and row.get("verdict") in (Verdict.ACCEPTED.value, Verdict.UNRECOGNISED.value)
                and (row.get("path"), row.get("content_digest")) != (path, core["content_digest"])
            ):
                verdict, reason = Verdict.REFUSED, "duplicate-request-id"
                break
    held_reason = None
    if verdict is Verdict.ACCEPTED:
        held_reason = _note_writer(store_id, core, label, cache_dir)
    if verdict is Verdict.ACCEPTED and held_reason is not None:
        verdict, reason = Verdict.UNRECOGNISED, held_reason
    elif verdict is Verdict.ACCEPTED:
        person = _resolve(known, core["fingerprint"])
        if person is None:
            verdict, reason = Verdict.UNRECOGNISED, "unknown-installation"
        else:
            reason = "known-installation"
    envelope: dict[str, Any] = {
        "store_id": store_id,
        "path": path,
        "request_id": core.get("request_id"),
        "fingerprint": core.get("fingerprint"),
        "writer_seq": core.get("writer_seq"),
        "content_digest": core.get("content_digest"),
        "verdict": verdict.value,
        "reason": reason,
    }
    if blob is not None:
        envelope["blob"] = blob
    envelope["first_seen"] = _first_seen(prior, store_id, envelope, clock)
    if verdict in (Verdict.ACCEPTED, Verdict.UNRECOGNISED) and label is not None:
        cites = _citations(label, person or core["fingerprint"], known, cache_dir)
        if cites:
            envelope["citations"] = cites
    if not any(_same_sighting(r, envelope) for r in prior):
        local.ledger(_LEDGER, cache_dir=cache_dir).append(envelope)
    if verdict is Verdict.ACCEPTED and retain_cores and isinstance(signed, Mapping):
        _retain(core, signed, cache_dir)
    return ArrivalResult(verdict, reason, person, envelope)


def _note_writer(
    store_id: str,
    core: Mapping[str, Any],
    label: Mapping[str, Any] | None,
    cache_dir: Path | str | None,
) -> str | None:
    """Record the writer of a validly signed item; the reason to hold the item, or ``None``.

    Notes the first sighting of the fingerprint (its own ``writer_label``, if the label
    carries one, is kept as an unverified claim) and observes ``(writer_seq,
    content_digest)`` for clone detection. A key flagged as in use in two places holds the
    item (``key-in-two-places``); state that cannot be read holds it too.
    """
    own = label.get("writer_label") if label is not None else None
    try:
        writers.note_writer(
            store_id,
            core["fingerprint"],
            label=own if isinstance(own, str) else None,
            introducer=None,
            cache_dir=cache_dir,
        )
        seen = writers.observe(
            store_id,
            core["fingerprint"],
            core["writer_seq"],
            core["content_digest"],
            cache_dir=cache_dir,
        )
    except (writers.WritersError, OSError, ValueError, local.LocalRefusal):
        return "writer-state-unreadable"
    return "key-in-two-places" if seen.held else None


def _resolve(known: Resolver | None, fingerprint: str) -> str | None:
    if known is None:
        return None
    try:
        found = known(fingerprint)
    except Exception:  # noqa: BLE001 - a resolver that fails knows nobody
        return None
    return found if isinstance(found, str) and found else None


def _first_seen(
    prior: Sequence[Mapping[str, Any]],
    store_id: str,
    envelope: Mapping[str, Any],
    clock: Callable[[], str],
) -> str:
    """The earliest recorded sighting of this request_id in the store, else now."""
    rid = envelope.get("request_id")
    if rid is not None:
        for row in prior:
            if row.get("store_id") == store_id and row.get("request_id") == rid:
                first = row.get("first_seen")
                if isinstance(first, str):
                    return first
    return clock()


_SIGHTING_KEYS = (
    "store_id",
    "path",
    "blob",
    "request_id",
    "content_digest",
    "verdict",
    "reason",
    "citations",
)


def _same_sighting(row: Mapping[str, Any], envelope: Mapping[str, Any]) -> bool:
    """Whether *row* already records this sighting (a re-sight appends nothing)."""
    return all(row.get(k) == envelope.get(k) for k in _SIGHTING_KEYS)


# -- citations and retained cores ---------------------------------------------------


def _retain(
    core: Mapping[str, Any], signed: Mapping[str, Any], cache_dir: Path | str | None
) -> None:
    rid = core["request_id"]
    if rid in load_cores(cache_dir):
        return
    local.ledger(_CORES, cache_dir=cache_dir).append(
        {
            "request_id": rid,
            "core": dict(core),
            "public_key": signed["public_key"],
            "sig": signed["sig"],
        }
    )


def load_cores(cache_dir: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """The retained signed cores by ``request_id``; ``{}`` when none, or the file is unreadable.

    An unreadable file reads as "no cores", which downgrades every citation (fail closed).
    """
    try:
        found = local.ledger(_CORES, cache_dir=cache_dir).read()
    except (OSError, ValueError, local.LocalRefusal):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in found:
        rid = row.get("request_id")
        if isinstance(rid, str):
            out.setdefault(rid, row)
    return out


def _downgraded(citation: Mapping[str, Any], page_signer: str) -> dict[str, Any]:
    out = {k: v for k, v in citation.items() if k != "asserter"}
    out["asserter"] = {
        "principal": page_signer,
        "kind": AsserterKind.AGENT_INFERENCE.value,
        "authorship": Authorship.DECLARED.value,
    }
    return out


def verify_citation(
    citation: Any,
    *,
    page_signer: str,
    cores: Mapping[str, Mapping[str, Any]],
    known: Resolver | None = None,
) -> dict[str, Any]:
    """*citation* unchanged when a retained signed core backs it, else downgraded.

    A citation is ``{request_id, fingerprint, asserter{principal, kind, authorship}}``.
    It is kept only when *cores* holds a core for its ``request_id`` whose signature
    verifies, whose fingerprint (and the public key's) matches the citation's, and whose
    signer *known* resolves to the cited ``asserter.principal``. Anything else, including a
    malformed citation, comes back with ``asserter`` replaced by
    ``{principal: page_signer, kind: agent-inference, authorship: declared}``.
    """
    if not isinstance(citation, Mapping):
        return _downgraded({}, page_signer)
    if _backed(citation, cores, known):
        return dict(citation)
    return _downgraded(citation, page_signer)


def _backed(
    citation: Mapping[str, Any],
    cores: Mapping[str, Mapping[str, Any]],
    known: Resolver | None,
) -> bool:
    rid, fp = citation.get("request_id"), citation.get("fingerprint")
    asserter = citation.get("asserter")
    if not (isinstance(rid, str) and isinstance(fp, str) and isinstance(asserter, Mapping)):
        return False
    kept = cores.get(rid)
    if not isinstance(kept, Mapping):
        return False
    block = _signed_block({"signed": {k: kept.get(k) for k in ("core", "public_key", "sig")}})
    if isinstance(block, str):
        return False
    core, pub, sig = block
    if core["request_id"] != rid or core["fingerprint"] != fp or not _signature_ok(core, pub, sig):
        return False
    principal = asserter.get("principal")
    return isinstance(principal, str) and _resolve(known, fp) == principal


def _citations(
    label: Mapping[str, Any],
    page_signer: str,
    known: Resolver | None,
    cache_dir: Path | str | None,
) -> list[dict[str, Any]]:
    cites = label.get("cites")
    if not isinstance(cites, list) or not cites:
        return []
    cores = load_cores(cache_dir)
    return [verify_citation(c, page_signer=page_signer, cores=cores, known=known) for c in cites]


# -- the checker sync_integrate calls -----------------------------------------------


#: ``(repo-relative path, remote bytes, blob id) -> (verdict, reason)`` for a held item that
#: is not accepted; ``None`` when the item is accepted or not in a held store.
ArrivalCheck = Callable[[str, bytes, str | None], tuple[str, str] | None]


def arrival_checker(
    config: Mapping[str, Any] | None,
    registry_root: Path | str,
    roots: Sequence[tuple[str, str]],
    *,
    cache_dir: Path | str | None = None,
) -> ArrivalCheck | None:
    """The arrival check for a repository, or ``None`` when no surface in it is held.

    *registry_root* is the directory a relative ``access.principals`` path and the default
    ``principals.yaml`` resolve against (the knowledge root). *roots* is
    ``(directory relative to the repository, surface name)`` for each surface the
    repository holds. A surface is held when a store in the local ``access:`` policy
    has ``location`` equal to its name and ``held: true``; that store's name is the
    receiving ``store_id``. A path belongs to the surface with the longest directory that
    contains it. A policy that does not compile gives ``None`` (the stamper ignores it too).
    """
    try:
        policy = load_policy(dict(config) if config is not None else None)
    except PolicyError:
        return None
    held_by_surface: dict[str, str] = {}
    for name, block in policy.stores.items():
        if block.get("held") is True and isinstance(block.get("location"), str):
            held_by_surface.setdefault(block["location"], name)
    mapped = [(rel.strip("/"), held_by_surface.get(surface)) for rel, surface in roots]
    if not any(store for _, store in mapped):
        return None
    arrival_policy = policy.data.get("arrival")
    retain = (
        isinstance(arrival_policy, Mapping)
        and arrival_policy.get("raw_retention") == RAW_RETENTION_KEEP
    )
    registry = _registry_resolver(config, registry_root)

    def check(path: str, data: bytes, blob: str | None) -> tuple[str, str] | None:
        owner = [(rel, store) for rel, store in mapped if rel == "" or path.startswith(rel + "/")]
        if not owner:
            return None
        store = max(owner, key=lambda pair: len(pair[0]))[1]
        if store is None:
            return None
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            result = ArrivalResult(Verdict.QUARANTINED, "not-utf-8")
            _record_undecodable(store, path, blob, cache_dir)
            return result.verdict.value, result.reason
        result = check_arrival(
            text,
            jsonl=path.endswith(".jsonl"),
            store_id=store,
            path=path,
            blob=blob,
            known=_store_resolver(config, registry_root, store, registry, cache_dir),
            cache_dir=cache_dir,
            retain_cores=retain,
        )
        return None if result.accepted else (result.verdict.value, result.reason)

    return check


def _record_undecodable(
    store_id: str, path: str, blob: str | None, cache_dir: Path | str | None
) -> None:
    envelope: dict[str, Any] = {
        "store_id": store_id,
        "path": path,
        "verdict": Verdict.QUARANTINED.value,
        "reason": "not-utf-8",
        "first_seen": _now(),
    }
    if blob is not None:
        envelope["blob"] = blob
    try:
        with local.lock(_LOCK, cache_dir=cache_dir):
            prior = _read_rows(_LEDGER, cache_dir)
            if not any(_same_sighting(r, envelope) for r in prior):
                local.ledger(_LEDGER, cache_dir=cache_dir).append(envelope)
    except (ArrivalError, OSError, ValueError, local.LocalRefusal):
        _LOGGER.warning("arrival of %s not recorded", path)


def _store_resolver(
    config: Mapping[str, Any] | None,
    registry_root: Path | str,
    store_id: str,
    registry: Resolver,
    cache_dir: Path | str | None,
) -> Resolver:
    """*registry*, or else the writers this installation honours in *store_id*.

    The honoured writers are those of the signed introductions in the store, under the
    local ``access.arrival.acceptance`` rule, on top of the principals registry and this
    installation itself (:func:`athenaeum.access.writers.accepted_writers`). Read on each
    call, so an introduction already in the tree counts. Anything unreadable knows nobody.
    """

    def resolver(fingerprint: str) -> str | None:
        person = registry(fingerprint)
        if person is not None:
            return person
        try:
            own = install_key.installation_id_if_present(cache_dir)
            honoured = writers.accepted_writers(
                writers.store_root_for(store_id, config, Path(registry_root)),
                store_id=store_id,
                own_fingerprint=own[1] if own is not None else None,
                acceptance=writers.acceptance_from_config(config),
                local_members=writers.registry_members(registry_root, config),
            )
        except (writers.WritersError, install_key.InstallKeyError, OSError, ValueError):
            return None
        return honoured.get(fingerprint)

    return resolver


def _registry_resolver(config: Mapping[str, Any] | None, registry_root: Path | str) -> Resolver:
    """A resolver over the principals registry, loaded on first use; failing, it knows nobody."""
    loaded: list[Any] = []

    def resolver(fingerprint: str) -> str | None:
        from athenaeum.access.principals import PrincipalsError, load_configured_principals

        if not loaded:
            try:
                loaded.append(load_configured_principals(Path(registry_root), dict(config or {})))
            except (PrincipalsError, OSError, ValueError):
                loaded.append(None)
        registry = loaded[0]
        if registry is None:
            return None
        person = registry._resolve_at(("install", fingerprint))  # not `.resolve`: lint R2
        return None if person is None else str(person.id)

    return resolver


# -- the store declaration is not authority -----------------------------------------


def _normalised(data: bytes) -> bytes:
    """*data* with line endings folded to ``\\n``, as a text read of the file sees them."""
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _digest_of(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(_normalised(data)).hexdigest()


def record_declaration_arrival(
    scope: str, data: bytes, *, cache_dir: Path | str | None = None
) -> None:
    """Record that *data* arrived by sync as the declaration of *scope* (a surface).

    Call it before the arriving bytes can reach the working tree. Raises
    :class:`ArrivalError` when the record cannot be made: the caller must then not apply
    the arrival, because an unrecorded arrival would read as this install's own edit.
    """
    row = {"scope": scope, "digest": _digest_of(data)}
    try:
        with local.lock(_LOCK, cache_dir=cache_dir):
            if any(
                r.get("scope") == scope and r.get("digest") == row["digest"]
                for r in _read_rows(_ARRIVALS, cache_dir)
            ):
                return
            local.ledger(_ARRIVALS, cache_dir=cache_dir).append({**row, "first_seen": _now()})
    except ArrivalError:
        raise
    except (OSError, ValueError, local.LocalRefusal) as exc:
        raise ArrivalError(f"the arrival of a store declaration was not recorded ({exc})") from exc


def trusted_declaration(
    scope: str, current: bytes | None, *, cache_dir: Path | str | None = None
) -> bytes | None:
    """The declaration bytes this install trusts for *scope*, given the working-tree *current*.

    * *current* is not a version that arrived by sync (or is absent): it is this install's
      own, and it becomes the pin and is returned.
    * *current* is an arrived version: the earlier pin is returned, or ``None`` when there
      is none (no trusted declaration).
    * The arrivals ledger cannot be read: *current* is treated as arrived.

    A version identical to an arrived one is treated as arrived, so a local edit must
    change the file. Line endings are folded before comparing.
    """
    try:
        arrived = {
            r.get("digest") for r in _read_rows(_ARRIVALS, cache_dir) if r.get("scope") == scope
        }
        known_ledger = True
    except ArrivalError:
        arrived, known_ledger = set(), False
    is_arrival = (not known_ledger) or (current is not None and _digest_of(current) in arrived)
    state = local.state(_PINS, cache_dir=cache_dir)
    try:
        stored = state.get()
        doc = _as_doc(stored.value if stored is not None else None)
    except (OSError, ValueError, local.LocalRefusal):
        doc = {}
    if is_arrival:
        return _pinned(doc.get(scope))
    try:
        if current is None:
            doc.pop(scope, None)
        else:
            doc[scope] = {"digest": _digest_of(current), "text": _b64(current)}
        with local.lock(_LOCK, cache_dir=cache_dir):
            state.put(doc, expect=local.ANY)
    except (OSError, ValueError, local.LocalRefusal) as exc:
        _LOGGER.warning("store declaration pin not saved (%s)", type(exc).__name__)
    return current


def _pinned(entry: Any) -> bytes | None:
    if not isinstance(entry, dict):
        return None
    try:
        return base64.b64decode(str(entry["text"]), validate=True)
    except (KeyError, ValueError, binascii.Error):
        return None
