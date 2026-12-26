# SPDX-License-Identifier: Apache-2.0
"""First-seen writers, deliberate acceptance and clone detection (athenaeum#3301).

Part of the access epic athenaeum#3282. The module is named ``writers`` and the facade
has no function of that name, so ``athenaeum.access.writers`` always resolves to this
module.

Layering: L3 (access). Imports the access package's own modules, the storage facade and
its machine-local kinds. Every function takes plain inputs (fingerprints, sequence
numbers, digests, paths); nothing here reads a record out of a store.

What is here
------------
* **First-seen registry** (:func:`note_writer`, :func:`sightings`). Machine-local, per
  store: the first time a writer fingerprint was seen, the label it gave itself and who
  introduced it. The label is the writer's own claim and is always shown as unverified.
* **Acceptance** (:func:`accept`, :func:`remove`). A ``manage-identities`` act: the right
  must be held and the channel must be local (:mod:`athenaeum.access.acts`). The act
  writes a **signed introduction** to ``<store>/_store/introductions/<id>.json``. Only a
  full ``SHA256:`` fingerprint is accepted; a prefix is refused.
* **Honouring introductions** (:func:`accepted_writers`, :func:`evaluate_introductions`).
  Which introductions this installation honours follows the local policy's
  ``access.arrival.acceptance`` (:func:`acceptance_from_config`). ``members.yaml`` is a
  derived view (:func:`write_members_view`), rewritten after each :func:`accept` and
  :func:`remove` from the set this installation then honours; nothing reads it back.
* **Clone detection** (:func:`observe`, :func:`is_held`, :func:`own_unknown_items`,
  :func:`next_writer_seq`). Only two different content digests under one
  ``(fingerprint, writer_seq)`` flag a key as in use in two places. Gaps and out-of-order
  arrival never do.
* **Peer answers** (:func:`peer_answer_honoured`): applied only if the local policy grants
  the person behind the peer installation ``approve`` on the store.
* **Links** (:func:`start_link`, :func:`countersign_link`, :func:`honoured_links`): two
  installations of one person tied by a statement that both signed.

Every signature is made with the installation key under a domain prefix of its own
(:data:`INTRODUCTION_DOMAIN`, :data:`LINK_DOMAIN`), on top of the key's own prefix, so a
signature made here cannot be replayed as any other record. Nothing here compares a
timestamp with the current time, and no signer-chosen date decides anything: the order of
introductions is the order the store's git history received them in.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import groupby
from pathlib import Path
from typing import Any

import yaml

from athenaeum.access import acts, install_key
from athenaeum.access.authorization import authorizer
from athenaeum.access.policy import PolicyError, load_policy
from athenaeum.access.principals import (
    PrincipalsError,
    load_configured_principals,
    load_principals,
)
from athenaeum.access.vocab import Right
from athenaeum.config import resolve_principals_path
from athenaeum.request_context import RequestContext
from athenaeum.storage import (
    ConflictError,
    DirView,
    StorageConfigError,
    StorageFacade,
    available_adapters,
    dir_view,
    local,
    repository,
)

log = logging.getLogger(__name__)

__all__ = [
    "INTRODUCTION_DOMAIN",
    "LINK_DOMAIN",
    "NOT_HONOURED_TEXT",
    "Honoured",
    "HonouredLink",
    "Ignored",
    "Introduction",
    "Observation",
    "OwnKeyReport",
    "PeerAnswer",
    "Sighting",
    "WritersError",
    "WritersRefused",
    "accept",
    "accepted_writers",
    "acceptance_from_config",
    "clone_flags",
    "countersign_link",
    "evaluate_introductions",
    "honoured_links",
    "is_held",
    "next_writer_seq",
    "note_writer",
    "notices",
    "observe",
    "own_unknown_items",
    "peer_answer_honoured",
    "registry_members",
    "remove",
    "require_full_fingerprint",
    "sightings",
    "start_link",
    "store_location",
    "store_root_for",
    "write_members_view",
    "writer_rows",
]

#: Prepended to the canonical introduction before the installation key signs it.
INTRODUCTION_DOMAIN = b"athenaeum-introduction-v1\0"
#: Prepended to the canonical link statement before either installation key signs it.
LINK_DOMAIN = b"athenaeum-link-v1\0"
#: What a peer answer is shown as when the local policy does not grant that peer ``approve``.
NOT_HONOURED_TEXT = "not honoured here"

_INTRODUCTIONS_DIR = "_store/introductions"
_LINKS_DIR = "_store/links"
_MEMBERS_FILE = "_store/members.yaml"
_FIRST_SEEN = "writers_first_seen"
_CLONE_LEDGER = "writers_clone_ledger"
_LOCK = "writers_lock"
_DOC_VERSION = 1
_MAX_RECORD_BYTES = 65_536
_FINGERPRINT_BODY = re.compile(r"[A-Za-z0-9+/]{43}")
_PERSON = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}")
_RECORD_ID = re.compile(r"[0-9a-f]{32}")
_AT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?Z")
_AT_FIRST = datetime(2000, 1, 1, tzinfo=UTC)
_AT_LAST = datetime(2999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)
_OWN_PERSON = "self"
_LABEL_LIMIT = 120


class WritersError(Exception):
    """An input is malformed or a machine-local record cannot be read (fail closed)."""


class WritersRefused(WritersError):
    """An act was refused: no right held, a non-local channel, or a key that cannot sign."""


# -- small helpers ----------------------------------------------------------------


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _at_now() -> str:
    """The date a new introduction carries: microsecond resolution, informational."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_at(text: str) -> datetime:
    """The instant of a record's ``at`` (whole seconds, or microseconds after a point).

    Raises :class:`ValueError` for a date outside ``_AT_FIRST``..``_AT_LAST``. ``at`` is
    set by the signer and never decides whether a record is honoured; it only breaks a tie
    between records that entered the store's history together (see :func:`_order`).
    """
    fmt = "%Y-%m-%dT%H:%M:%S.%fZ" if "." in text else "%Y-%m-%dT%H:%M:%SZ"
    when = datetime.strptime(text, fmt).replace(tzinfo=UTC)
    if not _AT_FIRST <= when <= _AT_LAST:
        raise ValueError(f"at {text} is outside the accepted dates")
    return when


_NOT_IN_HISTORY = 1 << 62


def _order(item: Introduction) -> tuple[int, int, datetime, str]:
    """The order introductions apply in.

    First the place of the commit that added the record to the store's history (a record
    not yet in the history comes after every one that is). Within one commit, ``remove``
    before ``accept``, so a removal never honours a record that arrived with it; then the
    record's own ``at`` and id, which only name the person among accepts of one commit.
    """
    place = _NOT_IN_HISTORY if item.seq is None else item.seq
    return (place, 0 if item.action == "remove" else 1, _parse_at(item.at), item.id)


def _canonical(obj: Mapping[str, Any]) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text: Any) -> bytes:
    if not isinstance(text, str):
        raise ValueError("not a string")
    return base64.b64decode(text, validate=True)


def _record_id(canonical: bytes) -> str:
    return hashlib.sha256(canonical).hexdigest()[:32]


def _well_formed_fingerprint(value: Any) -> bool:
    """Whether *value* is exactly what ``install_key.fingerprint_of`` produces."""
    if not isinstance(value, str) or not value.startswith("SHA256:"):
        return False
    body = value[len("SHA256:") :]
    if not _FINGERPRINT_BODY.fullmatch(body):
        return False
    try:
        raw = base64.b64decode(body + "=", validate=True)
    except (binascii.Error, ValueError):
        return False
    # 43 characters carry 258 bits for a 256-bit digest: the last character has two
    # spare bits, which must be zero in the one canonical spelling.
    return len(raw) == 32 and base64.b64encode(raw).decode("ascii").rstrip("=") == body


def require_full_fingerprint(value: Any) -> str:
    """*value* when it is a full ``SHA256:`` fingerprint; otherwise raise :class:`WritersError`.

    A prefix, a truncation, a missing ``SHA256:`` or a mangled spelling is refused: a
    short form would let a lookalike key be accepted by mistake.
    """
    if not _well_formed_fingerprint(value):
        raise WritersError(
            "a writer is named by its FULL fingerprint: 'SHA256:' followed by 43 characters "
            "(as `athenaeum keys show` prints it). A prefix, a truncation or a retyped "
            "spelling is refused."
        )
    assert isinstance(value, str)
    return value


def _person_id(value: Any) -> str:
    text = str(value).strip() if value is not None else ""
    if text.startswith("person:"):
        text = text[len("person:") :]
    if not _PERSON.fullmatch(text):
        raise WritersError(
            "the person must be 1-128 characters of letters, digits and ._@+- "
            "(optionally written person:<id>)"
        )
    return text


def _store_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WritersError("a store id is required")
    return value


def _clean(text: Any, limit: int = _LABEL_LIMIT) -> str | None:
    """*text* for display: control characters become spaces, at most *limit* characters."""
    if text is None:
        return None
    cleaned = "".join(c if c.isprintable() else " " for c in str(text)).strip()
    return cleaned[:limit] or None


def _authorize(
    name: str,
    context: RequestContext,
    *,
    store_id: str,
    config: Mapping[str, Any] | None,
    store: StorageFacade | None,
    cache_dir: Path | str | None,
) -> None:
    """Refuse unless *context* may perform the registered act *name* on *store_id*.

    The act rule of :mod:`athenaeum.access.acts` (the right held, the channel local),
    checked on :func:`store_location`, the same location the store's directory comes from.
    A store an ``access:`` policy does not describe is refused.
    """
    right = acts.required_right(name)
    if right is None:
        raise WritersRefused(f"refused: {name} is not a registered act")
    root = store.directory() if store is not None else None
    unusable = acts.config_unusable(store)
    if unusable is not None:
        raise WritersRefused("refused: not-permitted (athenaeum.yaml cannot be trusted)")
    location = store_location(store_id, config)
    verdict = authorizer(
        dict(config) if config is not None else None,
        root if root is not None else ".",
        cache_dir=cache_dir,
    ).check_act(context, right, location)
    if not verdict.allowed:
        raise WritersRefused(f"refused: {verdict.message}")


def _sign(domain: bytes, canonical: bytes, cache_dir: Path | str | None) -> tuple[bytes, bytes]:
    """``(public key, signature)`` over ``domain + canonical`` by this installation's key."""
    try:
        sig = install_key.sign(domain + canonical, cache_dir)
        return install_key.public_key(cache_dir), sig
    except install_key.InstallKeyError as exc:
        raise WritersRefused(f"refused: the installation key cannot sign ({exc})") from exc


def _verified(
    domain: bytes, fingerprint: Any, pub: bytes, canonical: bytes, sig: bytes
) -> str | None:
    """``None`` when *sig* verifies, otherwise the reason it does not."""
    if not _well_formed_fingerprint(fingerprint):
        return "bad-fingerprint"
    if install_key.fingerprint_of(pub) != fingerprint:
        return "key-mismatch"
    if not install_key.verify(fingerprint, pub, domain + canonical, sig):
        return "bad-signature"
    return None


def _read_json(view: DirView, name: str) -> tuple[dict[str, Any], str] | str:
    """``(record, version)`` of the JSON object at *name*, or the reason it is unusable."""
    try:
        got = view.files.read_versioned(name)
    except Exception as exc:  # noqa: BLE001 - an unreadable record is ignored, never honoured
        return f"unreadable ({type(exc).__name__})"
    if got is None:
        return "missing"
    data, version = got
    if len(data) > _MAX_RECORD_BYTES:
        return "too-large"
    try:
        doc = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return "malformed"
    if not isinstance(doc, dict):
        return "malformed"
    return doc, version


def _list_records(view: DirView, directory: str) -> list[tuple[str, str]]:
    """``(record id, file name)`` of each ``.json`` file directly in *directory*, sorted."""
    try:
        metas = view.files.list(directory + "/", recursive=False)
    except Exception as exc:  # noqa: BLE001 - an unlistable directory honours nothing
        log.warning("writers: cannot list %s (%s): nothing there is honoured", directory, exc)
        return []
    out = []
    for meta in metas:
        name = meta.key.name
        stem, dot, ext = name.rpartition("/")[2].rpartition(".")
        if dot and ext == "json" and stem:
            out.append((stem, name))
    return sorted(out)


def _put_new(view: DirView, name: str, record: Mapping[str, Any]) -> None:
    """Create *name*; a file that is already there is the same statement, so left alone."""
    data = (json.dumps(record, sort_keys=True, indent=2) + "\n").encode("utf-8")
    try:
        view.files.put(name, data, expect=None)
    except ConflictError:
        return


# -- policy and store resolution ----------------------------------------------------


def acceptance_from_config(config: Mapping[str, Any] | None) -> str | dict[str, int]:
    """The ``access.arrival.acceptance`` rule of *config*: ``any-member`` when unset.

    One of ``"any-member"``, ``"self-only"`` or ``{"quorum": k}``. A value that is none of
    those, or an ``access`` block that does not compile, raises :class:`WritersError`.
    """
    try:
        policy = load_policy(dict(config) if config is not None else None)
    except PolicyError as exc:
        raise WritersError(f"the access policy does not compile: {exc}") from exc
    arrival = policy.data.get("arrival")
    value = arrival.get("acceptance") if isinstance(arrival, Mapping) else None
    return _parse_acceptance(value)


def _parse_acceptance(value: Any) -> str | dict[str, int]:
    if value is None:
        return "any-member"
    if value in ("any-member", "self-only"):
        return str(value)
    if isinstance(value, Mapping) and set(value) == {"quorum"}:
        k = value["quorum"]
        if isinstance(k, int) and not isinstance(k, bool) and k >= 1:
            return {"quorum": k}
    raise WritersError(
        f"access.arrival.acceptance {value!r} is not any-member, self-only or {{quorum: <k>}}"
    )


def store_location(store_id: str, config: Mapping[str, Any] | None) -> str:
    """The storage location of *store_id*: the one name authorization and the store root use.

    With an ``access:`` policy, the store must be described in ``stores:`` with a
    ``location``, and that is the answer; otherwise :class:`WritersRefused` (fail closed).
    A single-user install (no ``access:`` block) has no stores block: the id itself is the
    location name (the default wiki surface is ``DEFAULT_ADAPTER_NAME``).
    """
    _store_id(store_id)
    try:
        policy = load_policy(dict(config) if config is not None else None)
    except PolicyError as exc:
        raise WritersError(f"the access policy does not compile: {exc}") from exc
    if policy.is_single_owner:
        return store_id
    block = policy.stores.get(store_id)
    location = block.get("location") if block is not None else None
    if not isinstance(location, str) or not location:
        raise WritersRefused(
            f"refused: store {store_id!r} is not described in the access policy's stores "
            "with a location"
        )
    return location


def store_root_for(store_id: str, config: Mapping[str, Any] | None, store: StorageFacade) -> Path:
    """The directory that holds *store_id*'s ``_store/`` folder: the root of :func:`store_location`.

    Raises what :func:`store_location` raises, so a store the policy does not describe is
    refused before anything is read or written.
    """
    return store_root_at(store_id, config, store.directory())


def store_root_at(store_id: str, config: Mapping[str, Any] | None, root: Path) -> Path:
    """:func:`store_root_for` for a caller that holds only the knowledge-root folder *root*.

    The arrival check runs while a store is being opened, so it has the folder and no
    store (athenaeum#3919).
    """
    location = store_location(store_id, config)
    try:
        adapters = available_adapters(dict(config) if config is not None else None)
        adapter = adapters.get(str(location))
        if adapter is None:
            raise StorageConfigError(
                f"unknown storage location {str(location)!r}; known locations: {sorted(adapters)}"
            )
        return adapter.resolve_root(root)
    except Exception as exc:
        raise WritersError(f"cannot find where store {store_id!r} is held: {exc}") from exc


def registry_members(store: StorageFacade, config: Mapping[str, Any] | None) -> dict[str, str]:
    """``{fingerprint: person id}`` of the installations the principals registry lists now.

    This installation's own accepted set, besides itself. An unreadable registry gives
    an empty set.
    """
    return registry_members_at(store.directory(), config)


def registry_members_at(root: Path, config: Mapping[str, Any] | None) -> dict[str, str]:
    """:func:`registry_members` for a caller that holds only the knowledge-root folder *root*.

    The arrival check runs while a store is being opened, so it has the folder and no
    store (athenaeum#3919).
    """
    try:
        registry = load_principals(resolve_principals_path(root, dict(config or {})))
    except (PrincipalsError, OSError):
        return {}
    out: dict[str, str] = {}
    for link in registry.links:
        key = link.identity_key
        if len(key) == 2 and key[0] == "install" and _well_formed_fingerprint(key[1]):
            person = registry._resolve_at(key)  # not `.resolve`: lint R2
            if person is not None:
                out[key[1]] = person.id
    return out


# -- first-seen registry ------------------------------------------------------------


@dataclass(frozen=True)
class Sighting:
    """One writer's first sighting in one store. ``label`` is the writer's own, unverified claim."""

    store_id: str
    fingerprint: str
    first_seen: str
    label: str | None
    introducer: str | None


def _first_seen_doc(cache_dir: Path | str | None) -> tuple[dict[str, Any], str | None]:
    try:
        got = local.state(_FIRST_SEEN, cache_dir=cache_dir).get()
    except (ValueError, UnicodeDecodeError, OSError) as exc:
        raise WritersError(f"the first-seen registry cannot be read ({exc})") from exc
    if got is None:
        return {"v": _DOC_VERSION, "stores": {}}, None
    doc = got.value
    if not (
        isinstance(doc, dict)
        and doc.get("v") == _DOC_VERSION
        and isinstance(doc.get("stores"), dict)
    ):
        raise WritersError("the first-seen registry is not a version-1 document; repair it by hand")
    return doc, got.version


def note_writer(
    store_id: str,
    fingerprint: str,
    *,
    label: str | None = None,
    introducer: str | None = None,
    cache_dir: Path | str | None = None,
    at: str | None = None,
) -> bool:
    """Record the first sighting of *fingerprint* in *store_id*; ``True`` when it is new.

    Idempotent: a writer already recorded keeps its first-seen time, label and introducer.
    *label* and *introducer* are the writer's own claims, stored with control characters
    removed and cut to a display length; nothing treats them as verified.
    """
    _store_id(store_id)
    require_full_fingerprint(fingerprint)
    with local.lock(_LOCK, cache_dir=cache_dir):
        doc, version = _first_seen_doc(cache_dir)
        rows = doc["stores"].setdefault(store_id, {})
        if not isinstance(rows, dict):
            raise WritersError("the first-seen registry has a malformed store entry")
        if fingerprint in rows:
            return False
        rows[fingerprint] = {
            "first_seen": at or _now(),
            "label": _clean(label),
            "introducer": _clean(introducer),
        }
        local.state(_FIRST_SEEN, cache_dir=cache_dir).put(doc, expect=version)
    return True


def sightings(
    store_id: str | None = None, *, cache_dir: Path | str | None = None
) -> list[Sighting]:
    """Every recorded first sighting (of *store_id* when given), sorted by time then fingerprint."""
    doc, _ = _first_seen_doc(cache_dir)
    out: list[Sighting] = []
    for sid, rows in doc["stores"].items():
        if store_id is not None and sid != store_id:
            continue
        if not isinstance(rows, dict):
            raise WritersError("the first-seen registry has a malformed store entry")
        for fp, row in rows.items():
            if not isinstance(row, dict) or not _well_formed_fingerprint(fp):
                raise WritersError("the first-seen registry has a malformed writer entry")
            out.append(
                Sighting(
                    sid,
                    fp,
                    str(row.get("first_seen") or ""),
                    _clean(row.get("label")),
                    _clean(row.get("introducer")),
                )
            )
    return sorted(out, key=lambda s: (s.first_seen, s.store_id, s.fingerprint))


# -- introductions ------------------------------------------------------------------


@dataclass(frozen=True)
class Introduction:
    """One verified introduction: *introducer* vouches for (``accept``) or removes *fingerprint*."""

    id: str
    action: str
    store_id: str
    fingerprint: str
    person: str | None
    introducer: str
    at: str
    #: For an introduction just written: whether the set this installation honours,
    #: re-evaluated right after, has the intended outcome (an ``accept`` is in it, a
    #: ``remove`` is out of it). ``False`` only for an ``accept`` under ``{quorum: k}``,
    #: which may need more signers.
    effective: bool = True
    #: For a ``remove`` just written: whether the fingerprint was honoured before it. A
    #: removal of a writer that was not a member yet still counts, and drops the accepts
    #: of it that are waiting for their signers.
    was_member: bool = True
    #: Place of the commit that added the record to the store's history; ``None`` when it
    #: is not in the history (yet). Set when records are read, never by the signer.
    seq: int | None = None


@dataclass(frozen=True)
class Ignored:
    """A record that was not honoured, and why (``reason`` is a short machine word)."""

    id: str
    reason: str


@dataclass(frozen=True)
class Honoured:
    """The members an evaluation honours and the records it ignored."""

    members: Mapping[str, str]
    ignored: tuple[Ignored, ...] = ()


def _introduction_payload(
    action: str,
    store_id: str,
    fingerprint: str,
    person: str | None,
    introducer: str,
    at: str,
) -> dict[str, Any]:
    return {
        "v": 1,
        "action": action,
        "store_id": store_id,
        "fingerprint": fingerprint,
        "person": person,
        "introducer": introducer,
        "at": at,
    }


def _history(store_root: Path | str) -> Any:
    """The git repository holding *store_root*, or ``None`` when the store has no history."""
    try:
        return repository(store_root)
    except (OSError, ValueError):
        return None


def _commit_record(
    repo: Any, store_root: Path | str, rid: str, action: str, fingerprint: str
) -> None:
    """Record an introduction in the store's history: one commit holding just that record.

    Order is the history's, so an accept made before a removal has to be in the history
    before the removal is, or it would be ordered after it.
    """
    name = Path(store_root) / _INTRODUCTIONS_DIR / f"{rid}.json"
    try:
        committed = repo.commit_paths([name], f"writers: {action} {fingerprint}")
    except Exception as exc:
        raise WritersRefused(
            f"refused: the {action} {rid} was written but could not be committed ({exc}); "
            "commit it to the store before relying on it"
        ) from exc
    if committed is None:
        raise WritersRefused(
            f"refused: the {action} {rid} was written but there was nothing to commit; "
            "commit it to the store before relying on it"
        )


_SHALLOW_REFUSAL = (
    "refused: this clone of the store has shallow history, so a removal cannot be "
    "ordered against the records pushed before it; fetch full history "
    "(`git fetch --unshallow`) and try again"
)


def _write_introduction(
    action: str,
    act: str,
    fingerprint: str,
    person: str | None,
    *,
    store_id: str,
    store_root: Path | str,
    context: RequestContext,
    config: Mapping[str, Any] | None,
    store: StorageFacade | None,
    cache_dir: Path | str | None,
    at: str | None,
) -> Introduction:
    require_full_fingerprint(fingerprint)
    _store_id(store_id)
    _authorize(
        act,
        context,
        store_id=store_id,
        config=config,
        store=store,
        cache_dir=cache_dir,
    )
    try:
        own = install_key.installation_id(cache_dir)[1]
    except install_key.InstallKeyError as exc:
        raise WritersRefused(f"refused: the installation key is unusable ({exc})") from exc
    seeds = registry_members(store, config) if store is not None else {}
    if action == "remove" and (fingerprint == own or fingerprint in seeds):
        who = "this installation" if fingerprint == own else "listed in the principals registry"
        raise WritersRefused(
            f"refused: {fingerprint} is {who} and cannot be removed here by an introduction; "
            "nothing was written"
        )
    acceptance = acceptance_from_config(config)
    repo = _history(store_root)
    folder = Path(store_root)
    view = dir_view(folder)
    if action == "remove" and repo is None:
        raise WritersRefused(
            "refused: this store has no git history, so a removal cannot be ordered against "
            "the records the removed writer pushed before it; nothing was written"
        )
    if repo is not None and repo.is_shallow():
        # a removal cannot be ordered here; and an accept written to a clone that holds
        # one would be signed and committed, then reported as refused when re-evaluated
        held, _ = _read_introductions(store_root, store_id)
        if action == "remove" or any(i.action == "remove" for i in held):
            raise WritersRefused(f"{_SHALLOW_REFUSAL}; nothing was written")
    was_member = True
    if action == "remove":
        was_member = fingerprint in accepted_writers(
            store_root,
            store_id=store_id,
            own_fingerprint=own,
            acceptance=acceptance,
            local_members=seeds,
        )
    when = at or _at_now()
    payload = _introduction_payload(action, store_id, fingerprint, person, own, when)
    canonical = _canonical(payload)
    pub, sig = _sign(INTRODUCTION_DOMAIN, canonical, cache_dir)
    rid = _record_id(canonical)
    _put_new(
        view,
        f"{_INTRODUCTIONS_DIR}/{rid}.json",
        {"payload": payload, "public_key": _b64(pub), "sig": _b64(sig)},
    )
    if repo is not None:
        _commit_record(repo, store_root, rid, action, fingerprint)
    members = accepted_writers(
        store_root,
        store_id=store_id,
        own_fingerprint=own,
        acceptance=acceptance,
        local_members=seeds,
    )
    try:
        write_members_view(view, members)
    except Exception as exc:  # noqa: BLE001 - a derived view never fails the act
        log.warning("writers: members.yaml not refreshed (%s)", exc)
    if action == "accept":
        # a seed (this installation, a registry member) keeps its own name
        effective = fingerprint == own or fingerprint in seeds or members.get(fingerprint) == person
    else:
        effective = fingerprint not in members
    if not effective and not (action == "accept" and isinstance(acceptance, dict)):
        honoured_as = members.get(fingerprint)
        if action == "remove":
            outcome = f"still honours {fingerprint}"
        elif honoured_as is None:
            outcome = f"does not honour {fingerprint}"
        else:
            outcome = f"honours {fingerprint} as {honoured_as!r}, not {person!r}"
        raise WritersRefused(
            f"refused: the {action} introduction {rid} was written, but re-evaluating the "
            f"store {outcome}; inspect `athenaeum writers list`"
        )
    return Introduction(
        rid, action, store_id, fingerprint, person, own, when, effective, was_member
    )


def accept(
    fingerprint: str,
    person: str,
    *,
    store_id: str,
    store_root: Path | str,
    context: RequestContext,
    config: Mapping[str, Any] | None,
    store: StorageFacade | None = None,
    cache_dir: Path | str | None = None,
    at: str | None = None,
) -> Introduction:
    """Accept the writer *fingerprint* as *person* in *store_id*: a signed introduction.

    The ``writers_accept`` act (``manage-identities``): refused unless *context* holds the
    right on a local channel. *fingerprint* must be the full form
    (:func:`require_full_fingerprint`). The introduction is written under *store_root* and
    signed by this installation's key; its ``at`` is informational. It then re-evaluates
    the store and raises
    :class:`WritersRefused` if the fingerprint is still not honoured here as *person*
    (unless the rule is ``{quorum: k}``, where ``effective`` is ``False``). Whether other
    installations honour it is their own policy's decision (:func:`accepted_writers`).
    ``_store/members.yaml`` is then rewritten from the set this installation honours.
    """
    return _write_introduction(
        "accept",
        "writers_accept",
        fingerprint,
        _person_id(person),
        store_id=store_id,
        store_root=store_root,
        context=context,
        config=config,
        store=store,
        cache_dir=cache_dir,
        at=at,
    )


def remove(
    fingerprint: str,
    *,
    store_id: str,
    store_root: Path | str,
    context: RequestContext,
    config: Mapping[str, Any] | None,
    store: StorageFacade | None = None,
    cache_dir: Path | str | None = None,
    at: str | None = None,
) -> Introduction:
    """Remove the writer *fingerprint* from *store_id*: a signed ``remove`` introduction.

    The same act and the same rules as :func:`accept` (``writers_remove``), including the
    re-evaluation: it raises :class:`WritersRefused` if the fingerprint is still honoured.
    The removal is committed to the store's git history, because the order of that history
    is what separates the records the writer pushed before the removal (which stay
    honoured) from those after it (which do not); a store with no git history refuses.
    Removing a writer does not revoke its push access: do that at the store's host. A
    seed (this installation, or an installation the principals registry lists) is refused
    before anything is written: an introduction cannot remove it here.
    """
    return _write_introduction(
        "remove",
        "writers_remove",
        fingerprint,
        None,
        store_id=store_id,
        store_root=store_root,
        context=context,
        config=config,
        store=store,
        cache_dir=cache_dir,
        at=at,
    )


def _parse_introduction(rid: str, doc: Mapping[str, Any], store_id: str) -> Introduction | Ignored:
    payload = doc.get("payload")
    if not isinstance(payload, dict) or payload.get("v") != 1:
        return Ignored(rid, "malformed")
    if payload.get("store_id") != store_id:
        return Ignored(rid, "wrong-store")
    action, person, at = payload.get("action"), payload.get("person"), payload.get("at")
    fingerprint, introducer = payload.get("fingerprint"), payload.get("introducer")
    if action not in ("accept", "remove") or not isinstance(at, str) or not _AT.fullmatch(at):
        return Ignored(rid, "malformed")
    try:
        _parse_at(at)
    except ValueError:
        return Ignored(rid, "malformed")
    if action == "accept" and not (isinstance(person, str) and _PERSON.fullmatch(person)):
        return Ignored(rid, "malformed")
    if action == "remove" and person is not None:
        return Ignored(rid, "malformed")
    if not isinstance(fingerprint, str) or not isinstance(introducer, str):
        return Ignored(rid, "malformed")
    if not _well_formed_fingerprint(fingerprint):
        return Ignored(rid, "bad-fingerprint")
    try:
        pub, sig = _unb64(doc.get("public_key")), _unb64(doc.get("sig"))
    except ValueError:
        return Ignored(rid, "malformed")
    canonical = _canonical(payload)
    reason = _verified(INTRODUCTION_DOMAIN, introducer, pub, canonical, sig)
    if reason is not None:
        return Ignored(rid, reason)
    if rid != _record_id(canonical):
        return Ignored(rid, "id-mismatch")
    return Introduction(rid, action, store_id, fingerprint, person, introducer, at)


def _read_introductions(
    store_root: Path | str, store_id: str
) -> tuple[list[Introduction], list[Ignored]]:
    """Every verified introduction, in :func:`_order`, and the records that were ignored."""
    good: list[Introduction] = []
    bad: list[Ignored] = []
    repo = _history(store_root)
    places: dict[str, int] = {}
    folder = Path(store_root)
    view = dir_view(folder)
    if repo is not None:
        places = repo.addition_order(folder / _INTRODUCTIONS_DIR)
    for rid, name in _list_records(view, _INTRODUCTIONS_DIR):
        got = _read_json(view, name)
        if isinstance(got, str):
            bad.append(Ignored(rid, got))
            continue
        parsed = _parse_introduction(rid, got[0], store_id)
        if isinstance(parsed, Ignored):
            bad.append(parsed)
        else:
            good.append(replace(parsed, seq=places.get(f"{rid}.json")))
    good.sort(key=_order)
    return good, bad


def evaluate_introductions(
    store_root: Path | str,
    *,
    store_id: str,
    own_fingerprint: str | None,
    acceptance: str | Mapping[str, Any] | None,
    local_members: Mapping[str, str] | None = None,
) -> Honoured:
    """The members this installation honours in *store_id*, and the records it ignored.

    Seeds are *local_members* plus this installation itself; an introduction never removes
    one. Records with a bad signature, a fingerprint that does not match its key, an id
    that is not the hash of the payload or another store's id are ignored and listed.

    The rest are replayed in the order the store's own history received them
    (:func:`_order`: the place of the commit that added each record, parents first; never
    the signer's ``at``). Records that entered one commit are applied together: every
    ``remove`` first, judged against the members as that commit found them, then the
    ``accept`` records to their fixed point. A record counts only if its signer is a member
    at that point:

    * ``any-member``: the signer is in the members. ``self-only``: the signer is this
      installation. ``{quorum: k}``: ``k`` distinct signers that are members have named the
      same fingerprint and person.
    * An ``accept`` whose signer is not a member yet waits for the signer's acceptance,
      however the history ordered the two (introductions can arrive in any order); one
      whose signer was removed is held for good. A ``remove`` whose signer is not a
      member is dropped, not queued. An ``accept`` placed before the latest counting
      removal of its fingerprint, queued or not, never re-admits it, and a removal wins
      over an accept of the same fingerprint in its own batch, member or not.
    * A shallow clone cannot order a removal, so a store that holds a ``remove`` and
      is shallow is refused (:class:`WritersRefused`: fetch full history).
    * A ``remove`` drops its fingerprint from the members and forgets the votes cast for
      it. What the removed writer introduced earlier stands: a removal revokes from the
      point it entered the history, the way revoking push access at the store's host
      does. Whatever the removed writer's key signs later is ignored, so a removed writer
      can neither accept nor remove anyone.
    * A record not yet in the history comes after every one that is. A store with no git
      history cannot order a removal, so its ``remove`` records are ignored and listed
      as ``no-history``; accepts are still honoured.
    """
    mode = _parse_acceptance(acceptance)
    k = mode["quorum"] if isinstance(mode, dict) else 1
    seed: dict[str, str] = dict(local_members or {})
    if own_fingerprint:
        seed.setdefault(own_fingerprint, _OWN_PERSON)
    intros, ignored = _read_introductions(store_root, store_id)
    repo = _history(store_root)
    has_history = repo is not None
    if repo is not None and repo.is_shallow() and any(i.action == "remove" for i in intros):
        raise WritersRefused(_SHALLOW_REFUSAL)
    if not has_history:
        dropped = [i for i in intros if i.action == "remove"]
        ignored.extend(Ignored(i.id, "no-history") for i in dropped)
        intros = [i for i in intros if i.action == "accept"]

    def counts(signer: str, members: Mapping[str, str]) -> bool:
        if mode == "self-only":
            return own_fingerprint is not None and signer == own_fingerprint
        return signer in members

    members: dict[str, str] = dict(seed)
    votes: dict[tuple[str, str], set[str]] = {}
    latest: dict[tuple[str, str], tuple[int, int, datetime, str]] = {}
    removed: set[str] = set()  # writers a counting removal named, members or not
    removed_at: dict[str, int] = {}  # fingerprint -> place of its latest counting removal
    waiting: dict[str, list[Introduction]] = {}  # accepts whose signer is not a member yet
    for _, batch in groupby(intros, key=lambda i: _NOT_IN_HISTORY if i.seq is None else i.seq):
        group = list(batch)
        place = group[0].seq if group[0].seq is not None else _NOT_IN_HISTORY
        gone = {
            r.fingerprint
            for r in group
            if r.action == "remove" and r.fingerprint not in seed and counts(r.introducer, members)
        }
        for fp in gone:
            # the removal wins over every accept of the fingerprint that is not after it,
            # in this batch too, whether or not the fingerprint is a member yet
            members.pop(fp, None)
            removed.add(fp)
            removed_at[fp] = max(removed_at.get(fp, -1), place)
            waiting.pop(fp, None)
        votes = {key: who for key, who in votes.items() if key[0] not in gone}
        latest = {key: at for key, at in latest.items() if key[0] not in gone}
        accepts = [a for a in group if a.action == "accept" and a.fingerprint not in seed]

        def stale(a: Introduction) -> bool:
            """An accept that is not after the latest removal of its fingerprint."""
            at_place = _NOT_IN_HISTORY if a.seq is None else a.seq
            return removed_at.get(a.fingerprint, -1) >= at_place

        accepts = [a for a in accepts if not stale(a)]
        changed = True
        while changed:
            changed = False
            for fp in [fp for fp in waiting if fp in members]:
                accepts.extend(a for a in waiting.pop(fp) if not stale(a))
                changed = True
            for a in accepts:
                if not counts(a.introducer, members):
                    # a record from a writer not accepted yet waits for its signer's
                    # acceptance; one from a removed writer is held for good
                    if a.introducer not in removed and mode != "self-only":
                        pending = waiting.setdefault(a.introducer, [])
                        if all(w.id != a.id for w in pending):
                            pending.append(a)
                    continue
                assert a.person is not None
                key = (a.fingerprint, a.person)
                voters = votes.setdefault(key, set())
                latest[key] = max(latest.get(key, _order(a)), _order(a))
                if a.introducer not in voters:
                    voters.add(a.introducer)
                    changed = True
                if len(voters) >= k and a.fingerprint not in members:
                    members[a.fingerprint] = a.person
                    changed = True
        # when several people qualify for one fingerprint, the latest accept names it
        named: dict[str, tuple[int, int, datetime, str]] = {}
        for (fp, person), voters in votes.items():
            if len(voters) >= k and (fp not in named or latest[(fp, person)] > named[fp]):
                named[fp] = latest[(fp, person)]
                members[fp] = person
    return Honoured(members, tuple(ignored))


def accepted_writers(
    store_root: Path | str,
    *,
    store_id: str,
    own_fingerprint: str | None,
    acceptance: str | Mapping[str, Any] | None,
    local_members: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """``{fingerprint: person}`` this installation honours; see :func:`evaluate_introductions`."""
    return dict(
        evaluate_introductions(
            store_root,
            store_id=store_id,
            own_fingerprint=own_fingerprint,
            acceptance=acceptance,
            local_members=local_members,
        ).members
    )


def write_members_view(view: DirView, members: Mapping[str, str]) -> None:
    """Write ``_store/members.yaml`` through *view* (a view over the store's root) from *members*.

    It is a derived view for people to read.

    The engine never reads it back; it is not authority for anything, and editing it
    changes nothing.
    """
    header = (
        "# Derived view, rewritten from the signed introductions this installation honours.\n"
        "# It is never read as authority: editing it changes nothing.\n"
    )
    body = yaml.safe_dump(
        {"members": [{"fingerprint": fp, "person": members[fp]} for fp in sorted(members)]},
        sort_keys=False,
    )
    view.files.put(_MEMBERS_FILE, (header + body).encode("utf-8"))


# -- clone detection ----------------------------------------------------------------


@dataclass(frozen=True)
class Observation:
    """What :func:`observe` found: ``new``, ``repeat`` or ``conflict``, and if the key is held."""

    status: str
    held: bool


@dataclass(frozen=True)
class OwnKeyReport:
    """Items found under this installation's own key that it does not remember."""

    unknown_seqs: tuple[int, ...]
    next_seq: int
    warning: str | None


def _clone_rows(cache_dir: Path | str | None) -> list[dict[str, Any]]:
    try:
        rows = local.ledger(_CLONE_LEDGER, cache_dir=cache_dir).read()
    except (ValueError, UnicodeDecodeError, OSError) as exc:
        raise WritersError(f"the clone ledger cannot be read ({exc})") from exc
    if not all(isinstance(r, dict) for r in rows):
        raise WritersError("the clone ledger has a line that is not a record")
    return rows


def _check_seq(writer_seq: Any) -> int:
    if isinstance(writer_seq, bool) or not isinstance(writer_seq, int) or writer_seq < 0:
        raise WritersError("writer_seq must be a non-negative integer")
    return writer_seq


def observe(
    store_id: str,
    fingerprint: str,
    writer_seq: int,
    content_digest: str,
    *,
    cache_dir: Path | str | None = None,
    at: str | None = None,
) -> Observation:
    """Note an item from *fingerprint* with *writer_seq* and *content_digest* in *store_id*.

    The first digest seen under a ``(fingerprint, writer_seq)`` is remembered. The same
    digest again is a ``repeat`` and changes nothing. A different digest under the same
    pair is a ``conflict``: the key is flagged as in use in two places, and
    :func:`is_held` is true for it from then on. Order never matters: ``3, 1, 2`` and
    gaps are all ``new``. Raises :class:`WritersError` when the ledger cannot be read.
    """
    _store_id(store_id)
    require_full_fingerprint(fingerprint)
    seq = _check_seq(writer_seq)
    if not isinstance(content_digest, str) or not content_digest:
        raise WritersError("a content digest is required")
    ledger = local.ledger(_CLONE_LEDGER, cache_dir=cache_dir)
    with local.lock(_LOCK, cache_dir=cache_dir):
        rows = _clone_rows(cache_dir)
        held = any(
            r.get("type") == "flag" and r.get("store") == store_id and r.get("fp") == fingerprint
            for r in rows
        )
        seen = [
            r
            for r in rows
            if r.get("type") == "seen"
            and r.get("store") == store_id
            and r.get("fp") == fingerprint
            and r.get("seq") == seq
        ]
        stamp = at or _now()
        if not seen:
            ledger.append(
                {
                    "type": "seen",
                    "store": store_id,
                    "fp": fingerprint,
                    "seq": seq,
                    "digest": content_digest,
                    "at": stamp,
                }
            )
            return Observation("new", held)
        digests = sorted({str(r.get("digest")) for r in seen} | {content_digest})
        if len(digests) == 1:
            return Observation("repeat", held)
        if not held:
            ledger.append(
                {
                    "type": "flag",
                    "store": store_id,
                    "fp": fingerprint,
                    "seq": seq,
                    "digests": digests,
                    "at": stamp,
                }
            )
        return Observation("conflict", True)


def is_held(store_id: str, fingerprint: str, *, cache_dir: Path | str | None = None) -> bool:
    """Whether new items from *fingerprint* in *store_id* are held (the key was flagged).

    An unreadable ledger holds: it cannot show that the key is clean.
    """
    try:
        rows = _clone_rows(cache_dir)
    except WritersError:
        return True
    return any(
        r.get("type") == "flag" and r.get("store") == store_id and r.get("fp") == fingerprint
        for r in rows
    )


def clone_flags(*, cache_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Every flag: ``store_id``, ``fingerprint``, ``writer_seq`` and ``at``, oldest first."""
    return [
        {
            "store_id": str(r.get("store")),
            "fingerprint": str(r.get("fp")),
            "writer_seq": r.get("seq"),
            "at": str(r.get("at") or ""),
        }
        for r in _clone_rows(cache_dir)
        if r.get("type") == "flag"
    ]


def next_writer_seq(remembered_seqs: Iterable[int], observed_seqs: Iterable[int]) -> int:
    """A ``writer_seq`` above every one remembered or observed under this installation's key.

    ``1`` when there are none. A number is never reused, so items found under the own key
    that this installation does not remember cannot be collided with.
    """
    seen = [*remembered_seqs, *observed_seqs]
    return (max(seen) + 1) if seen else 1


def own_unknown_items(
    store_id: str,
    own_fingerprint: str,
    remembered_seqs: Iterable[int],
    observed_seqs: Iterable[int],
) -> OwnKeyReport:
    """Items under this installation's own key that it does not remember writing.

    *remembered_seqs* are the sequence numbers this installation knows it wrote;
    *observed_seqs* those seen in the store under its own fingerprint. The report carries a
    warning (the key may be in use elsewhere, or local state was lost) and the number to
    continue from, :func:`next_writer_seq`.
    """
    remembered = set(remembered_seqs)
    observed = set(observed_seqs)
    unknown = tuple(sorted(observed - remembered))
    warning = None
    if unknown:
        shown = ", ".join(str(n) for n in unknown[:10]) + (", ..." if len(unknown) > 10 else "")
        warning = (
            f"store {store_id!r} holds {len(unknown)} item(s) under this installation's own key "
            f"{own_fingerprint} that it does not remember writing (sequence {shown}); the key "
            "may be in use in another place, or local state was lost. Numbering continues "
            "above them."
        )
    return OwnKeyReport(unknown, next_writer_seq(remembered, observed), warning)


# -- peer answers -------------------------------------------------------------------


@dataclass(frozen=True)
class PeerAnswer:
    """Whether a peer installation's answer is applied here. ``display`` is what is shown."""

    honoured: bool
    person: str | None
    display: str
    reason: str


def _not_honoured(reason: str, person: str | None = None) -> PeerAnswer:
    return PeerAnswer(False, person, NOT_HONOURED_TEXT, reason)


def peer_answer_honoured(
    peer_fingerprint: str,
    *,
    store_id: str,
    config: Mapping[str, Any] | None,
    store: StorageFacade,
    cache_dir: Path | str | None = None,
) -> PeerAnswer:
    """Whether an answer from the installation *peer_fingerprint* is applied in *store_id*.

    Applied only when the principals registry names the person behind that installation
    and the local policy grants that person ``approve`` on the store (the store needs a
    ``location`` in the policy). An unknown peer, a store the policy does not describe, an
    ``athenaeum.yaml`` that cannot be trusted or a missing grant all give ``not honoured
    here``. What the peer's own installation allows is never consulted.
    """
    if acts.config_unusable(store) is not None:
        return _not_honoured("config-unusable")
    try:
        policy = load_policy(dict(config) if config is not None else None)
        registry = load_configured_principals(store, dict(config or {}))
    except (PolicyError, PrincipalsError, OSError):
        return _not_honoured("policy-or-registry-unusable")
    block = policy.stores.get(store_id)
    location = block.get("location") if block is not None else None
    if not isinstance(location, str) or not location:
        return _not_honoured("store-not-in-policy")
    person = registry._resolve_at(("install", peer_fingerprint))  # not `.resolve`: lint R2
    if person is None:
        return _not_honoured("unknown-installation")
    actor = {
        "id": person.id,
        "kind": "person",
        "proof": "key-signed",
        "channel": "hand-edit",
    }
    verdict = authorizer(
        dict(config) if config is not None else None, store.directory(), cache_dir=cache_dir
    ).check_recorded(actor, Right.APPROVE, location)
    if not verdict.allowed:
        return _not_honoured("no-approve-grant", person.id)
    return PeerAnswer(True, person.id, "honoured", "approve-granted")


# -- links ----------------------------------------------------------------------------


@dataclass(frozen=True)
class HonouredLink:
    """Two installations of *person*, tied by a statement both signed."""

    id: str
    person: str
    a: str
    b: str


def _link_statement(store_id: str, person: str, a: str, b: str, at: str) -> dict[str, Any]:
    return {"v": 1, "store_id": store_id, "person": person, "a": a, "b": b, "at": at}


def start_link(
    other_fingerprint: str,
    person: str,
    *,
    store_id: str,
    store_root: Path | str,
    context: RequestContext,
    config: Mapping[str, Any] | None,
    store: StorageFacade | None = None,
    cache_dir: Path | str | None = None,
    at: str | None = None,
) -> str:
    """Write this installation's half of a link to *other_fingerprint*; returns the link id.

    The ``writers_link`` act. The statement names both installations and *person*; it is
    honoured only once the other installation countersigns it (:func:`countersign_link`).
    """
    require_full_fingerprint(other_fingerprint)
    who = _person_id(person)
    _store_id(store_id)
    _authorize(
        "writers_link",
        context,
        store_id=store_id,
        config=config,
        store=store,
        cache_dir=cache_dir,
    )
    try:
        own = install_key.installation_id(cache_dir)[1]
    except install_key.InstallKeyError as exc:
        raise WritersRefused(f"refused: the installation key is unusable ({exc})") from exc
    if other_fingerprint == own:
        raise WritersError("a link ties two different installations")
    statement = _link_statement(store_id, who, own, other_fingerprint, at or _now())
    canonical = _canonical(statement)
    pub, sig = _sign(LINK_DOMAIN, canonical, cache_dir)
    rid = _record_id(canonical)
    folder = Path(store_root)
    _put_new(
        dir_view(folder),
        f"{_LINKS_DIR}/{rid}.json",
        {"statement": statement, "a": {"public_key": _b64(pub), "sig": _b64(sig)}},
    )
    return rid


def _half_ok(statement: Mapping[str, Any], side: str, half: Any) -> bool:
    if not isinstance(half, dict):
        return False
    try:
        pub, sig = _unb64(half.get("public_key")), _unb64(half.get("sig"))
    except ValueError:
        return False
    return _verified(LINK_DOMAIN, statement.get(side), pub, _canonical(statement), sig) is None


def _link_statement_ok(doc: Mapping[str, Any], store_id: str) -> dict[str, Any] | None:
    st = doc.get("statement")
    if not isinstance(st, dict) or st.get("v") != 1 or st.get("store_id") != store_id:
        return None
    person, at = st.get("person"), st.get("at")
    if not (isinstance(person, str) and _PERSON.fullmatch(person)):
        return None
    if not (isinstance(at, str) and _AT.fullmatch(at)):
        return None
    if not (_well_formed_fingerprint(st.get("a")) and _well_formed_fingerprint(st.get("b"))):
        return None
    if st["a"] == st["b"]:
        return None
    return st


def countersign_link(
    link_id: str,
    *,
    store_id: str,
    store_root: Path | str,
    context: RequestContext,
    config: Mapping[str, Any] | None,
    store: StorageFacade | None = None,
    cache_dir: Path | str | None = None,
) -> HonouredLink:
    """Add this installation's signature to the link *link_id* that names it as ``b``.

    The ``writers_link`` act. The first half must verify before anything is signed, and the
    countersignature is over the same bytes.
    """
    if not isinstance(link_id, str) or not _RECORD_ID.fullmatch(link_id):
        raise WritersError("a link id is 32 lowercase hexadecimal characters")
    _store_id(store_id)
    _authorize(
        "writers_link",
        context,
        store_id=store_id,
        config=config,
        store=store,
        cache_dir=cache_dir,
    )
    name = f"{_LINKS_DIR}/{link_id}.json"
    folder = Path(store_root)
    view = dir_view(folder)
    got = _read_json(view, name)
    if isinstance(got, str):
        raise WritersError(f"link {link_id}: {got}")
    doc, version = got
    statement = _link_statement_ok(doc, store_id)
    if statement is None or not _half_ok(statement, "a", doc.get("a")):
        raise WritersError(f"link {link_id} is not a valid first half for store {store_id!r}")
    try:
        own = install_key.installation_id(cache_dir)[1]
    except install_key.InstallKeyError as exc:
        raise WritersRefused(f"refused: the installation key is unusable ({exc})") from exc
    if own != statement["b"]:
        raise WritersError(f"link {link_id} names another installation as the second party")
    pub, sig = _sign(LINK_DOMAIN, _canonical(statement), cache_dir)
    doc["b"] = {"public_key": _b64(pub), "sig": _b64(sig)}
    data = (json.dumps(doc, sort_keys=True, indent=2) + "\n").encode("utf-8")
    try:
        view.files.put(name, data, expect=version)
    except ConflictError as exc:
        raise WritersRefused(
            f"refused: link {link_id} changed while it was being countersigned; run it again"
        ) from exc
    return HonouredLink(link_id, statement["person"], statement["a"], statement["b"])


def honoured_links(
    store_root: Path | str, *, store_id: str
) -> tuple[list[HonouredLink], list[Ignored]]:
    """The links both of whose signatures verify, and the records that are not honoured.

    A link that only one installation has signed is listed as ``one-sided``. A link ties
    installations to a person; it does not by itself accept either one as a writer.
    """
    links: list[HonouredLink] = []
    ignored: list[Ignored] = []
    folder = Path(store_root)
    view = dir_view(folder)
    for rid, name in _list_records(view, _LINKS_DIR):
        got = _read_json(view, name)
        if isinstance(got, str):
            ignored.append(Ignored(rid, got))
            continue
        doc = got[0]
        statement = _link_statement_ok(doc, store_id)
        if statement is None:
            ignored.append(Ignored(rid, "malformed"))
        elif rid != _record_id(_canonical(statement)):
            ignored.append(Ignored(rid, "id-mismatch"))
        elif not _half_ok(statement, "a", doc.get("a")):
            ignored.append(Ignored(rid, "bad-signature"))
        elif doc.get("b") is None:
            ignored.append(Ignored(rid, "one-sided"))
        elif not _half_ok(statement, "b", doc.get("b")):
            ignored.append(Ignored(rid, "bad-signature"))
        else:
            links.append(HonouredLink(rid, statement["person"], statement["a"], statement["b"]))
    return links, ignored


# -- reports --------------------------------------------------------------------------


def _members_for(
    store_id: str,
    config: Mapping[str, Any] | None,
    store: StorageFacade,
    cache_dir: Path | str | None,
) -> tuple[dict[str, str], str | None]:
    """``(honoured members, own fingerprint)``; the seed alone when the store cannot be read.

    A :class:`WritersRefused` (a shallow clone holding a removal) is not swallowed: it
    propagates, so the caller shows it rather than a list that is wrong.
    """
    own_id = install_key.installation_id_if_present(cache_dir)
    own = own_id[1] if own_id else None
    seed = registry_members(store, config)
    try:
        root = store_root_for(store_id, config, store)
        members = accepted_writers(
            root,
            store_id=store_id,
            own_fingerprint=own,
            acceptance=acceptance_from_config(config),
            local_members=seed,
        )
    except WritersRefused:
        raise
    except WritersError as exc:
        log.debug("writers: introductions of %s not read (%s)", store_id, exc)
        members = dict(seed)
        if own:
            members.setdefault(own, _OWN_PERSON)
    return members, own


def writer_rows(
    store_id: str,
    *,
    config: Mapping[str, Any] | None,
    store: StorageFacade,
    cache_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """One row per writer known in *store_id*, for ``writers list``.

    Keys: ``fingerprint``, ``first_seen``, ``label`` (a self-given claim), ``introducer``,
    ``accepted_as`` (a person or ``None``), ``held`` (new items are held) and ``clone_flag``.
    Raises :class:`WritersRefused` when this clone cannot evaluate the store (shallow
    history holding a removal).
    """
    members, _ = _members_for(store_id, config, store, cache_dir)
    seen = {s.fingerprint: s for s in sightings(store_id, cache_dir=cache_dir)}
    flagged = {
        f["fingerprint"] for f in clone_flags(cache_dir=cache_dir) if f["store_id"] == store_id
    }
    rows = []
    for fp in sorted({*seen, *members, *flagged}):
        s = seen.get(fp)
        rows.append(
            {
                "fingerprint": fp,
                "first_seen": s.first_seen if s else None,
                "label": s.label if s else None,
                "introducer": s.introducer if s else None,
                "accepted_as": members.get(fp),
                "held": is_held(store_id, fp, cache_dir=cache_dir),
                "clone_flag": fp in flagged,
            }
        )
    return rows


def notices(
    store: StorageFacade,
    config: Mapping[str, Any] | None,
    *,
    cache_dir: Path | str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """What ``athenaeum status`` shows about writers: ``new_writers``, ``clone_flags``, ``refused``.

    ``new_writers`` has a row (store, full fingerprint, first-seen date, label, introducer)
    for each sighting not honoured as a member. Both are empty on an install that has
    seen no writer, so a zero-config install shows nothing. ``refused`` has a row
    (``store_id``, ``reason``) for each store this clone cannot evaluate; no writer of it
    is listed as new, because accepting it would be refused too.
    """
    new: list[dict[str, Any]] = []
    refused: dict[str, str] = {}
    members_by_store: dict[str, dict[str, str]] = {}
    for s in sightings(cache_dir=cache_dir):
        if s.store_id in refused:
            continue
        members = members_by_store.get(s.store_id)
        if members is None:
            try:
                members = members_by_store[s.store_id] = _members_for(
                    s.store_id, config, store, cache_dir
                )[0]
            except WritersRefused as exc:
                log.warning("writers: store %s not evaluated (%s)", s.store_id, exc)
                refused[s.store_id] = str(exc)
                continue
        if s.fingerprint not in members:
            new.append(
                {
                    "store_id": s.store_id,
                    "fingerprint": s.fingerprint,
                    "first_seen": s.first_seen,
                    "label": s.label,
                    "introducer": s.introducer,
                }
            )
    return {
        "new_writers": new,
        "clone_flags": clone_flags(cache_dir=cache_dir),
        "refused": [{"store_id": k, "reason": v} for k, v in refused.items()],
    }
