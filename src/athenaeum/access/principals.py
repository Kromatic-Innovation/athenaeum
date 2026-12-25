# SPDX-License-Identifier: Apache-2.0
"""Principals registry: the known-identities list (access epic athenaeum#3286).

``principals.yaml`` names the people and services an install knows and links
identity keys to them. It labels and links; it never confers a right. Rights
come from the store declaration and policy, never from this file, and nothing
here may be read as a grant.

Format (version 2):

.. code-block:: yaml

    version: 2
    people:
      - id: ada
        label: Ada Example
        identities:
          - {iss: https://idp.example.org, sub: u-1}
          - {ldap: {base: "dc=example,dc=org", uid: ada}, valid_from: 2026-03-01}
          - {iss: https://old-idp.example.org, sub: u-9, revoked_at: 2026-05-01}
    services:
      - id: release-bot
        label: Release bot
        owner: ada            # required: a service always has an owner
        identities:
          - {iss: https://idp.example.org, sub: svc-release}
    installations:
      - fingerprint: "SHA256:abc123"
        label: Ada's laptop
        person: ada
        accepted_by: ada
        valid_from: 2026-04-01T09:00:00Z
        revoked_at: null

Identity keys reuse :func:`athenaeum.models.asserter_identity_key` (the
``(iss, sub)`` and Entra shapes) and add ``("install", "SHA256:<base64>")`` and
``("ldap", base, uid)``.

Links carry ``valid_from``. :meth:`PrincipalRegistry.resolve` answers as of a
time. A link added through :meth:`PrincipalRegistry.with_link` cannot start
before now, nor before an existing link for the same key, so it never changes
what an earlier timestamp resolves to. That guarantee is for links added through
the API only: the principals file is plain YAML, and editing it by hand is a
local manage-identities act on the machine that holds the store, which can
change history. An installation resolves from its ``valid_from`` until its
``revoked_at``.

A version-1 writer registry (``writers:``, the old ``writer-registry.yaml``) is
read and upgraded in memory (:func:`load_writer_registry`).

Layering: L3 (access). Reads :mod:`athenaeum.models`, :mod:`athenaeum.config`
and :mod:`athenaeum.storage`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

from athenaeum import storage
from athenaeum.access.vocab import PrincipalKind
from athenaeum.config import resolve_principals_path
from athenaeum.models import ASSERTER_TYPES, asserter_identity_key
from athenaeum.storage import read_file

__all__ = [
    "LABELS_NOT_VERIFIES_SENTENCE",
    "PRINCIPALS_VERSION",
    "SUPPORTED_REGISTRY_VERSION",
    "Link",
    "Principal",
    "PrincipalRegistry",
    "PrincipalsError",
    "WriterEntry",
    "WriterRegistry",
    "WriterRegistryError",
    "load_configured_principals",
    "load_principals",
    "load_writer_registry",
    "parse_principals",
    "parse_writer_registry",
    "upgrade_writer_registry",
]

#: The current ``principals.yaml`` schema version.
PRINCIPALS_VERSION = 2

#: The legacy writer-registry schema version, still read and upgraded.
SUPPORTED_REGISTRY_VERSION = 1

#: Stated verbatim in ``docs/design/writer-identity.md``; a test pins it.
LABELS_NOT_VERIFIES_SENTENCE = (
    "A writer-registry entry labels a writer; it does not verify one, "
    "and it never confers authority."
)

_FINGERPRINT_RE = re.compile(r"^SHA256:[A-Za-z0-9+/]+={0,2}$")
_MIN_TIME = datetime.min.replace(tzinfo=UTC)


class PrincipalsError(ValueError):
    """Raised when a principals (or legacy writer-registry) file is malformed."""


class WriterRegistryError(PrincipalsError):
    """Raised when the writer registry file is malformed.

    Loud by design, like :class:`athenaeum.authority.AuthorityManifestError`:
    a registry an operator started must never silently read as empty.
    """


@dataclass(frozen=True)
class WriterEntry:
    """One labelled writer. ``identity_key`` is never empty."""

    label: str
    kind: str
    identity_key: tuple[str, ...]


@dataclass(frozen=True)
class WriterRegistry:
    """A loaded, validated registry. Labels only; see the module docstring."""

    version: int
    writers: tuple[WriterEntry, ...] = ()

    def lookup(self, identity_key: tuple[str, ...]) -> WriterEntry | None:
        """Return the entry labelled for *identity_key*, or ``None``."""
        if not identity_key:
            return None
        for entry in self.writers:
            if entry.identity_key == tuple(identity_key):
                return entry
        return None

    def lookup_asserter(self, asserter: dict[str, object] | None) -> WriterEntry | None:
        """Label an ``asserter`` block by its :func:`asserter_identity_key`."""
        return self.lookup(asserter_identity_key(asserter))


def _require_nonempty_str(value: Any, field_name: str, *, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WriterRegistryError(
            f"writer registry: {where} has a missing/empty {field_name!r} field"
        )
    return value.strip()


def parse_writer_registry(text: str) -> WriterRegistry:
    """Parse + validate registry YAML text.

    Raises :class:`WriterRegistryError` naming the defect: unparseable YAML,
    an empty or non-mapping document, a missing or wrong ``version``, a
    non-list ``writers``, an entry that is not a mapping, a missing
    ``label``, a ``type`` outside :data:`~athenaeum.models.ASSERTER_TYPES`,
    an entry from which :func:`~athenaeum.models.asserter_identity_key`
    derives no key, a duplicate label, or a duplicate identity key.
    """
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise WriterRegistryError(f"writer registry: invalid YAML ({exc})") from exc

    if raw is None:
        raise WriterRegistryError("writer registry: empty document")
    if not isinstance(raw, dict):
        raise WriterRegistryError(
            f"writer registry: top-level document must be a mapping (got {type(raw).__name__})"
        )

    version = raw.get("version")
    if version != SUPPORTED_REGISTRY_VERSION:
        raise WriterRegistryError(
            f"writer registry: unsupported version {version!r} "
            f"(expected {SUPPORTED_REGISTRY_VERSION})"
        )

    raw_writers = raw.get("writers")
    if raw_writers is None:
        raw_writers = []
    if not isinstance(raw_writers, list):
        raise WriterRegistryError("writer registry: 'writers' must be a list")

    writers: list[WriterEntry] = []
    seen_labels: set[str] = set()
    seen_keys: set[tuple[str, ...]] = set()
    for idx, entry in enumerate(raw_writers):
        where = f"writers[{idx}]"
        if not isinstance(entry, dict):
            raise WriterRegistryError(
                f"writer registry: {where} must be a mapping (got {type(entry).__name__})"
            )
        label = _require_nonempty_str(entry.get("label"), "label", where=where)
        if label in seen_labels:
            raise WriterRegistryError(f"writer registry: duplicate writer label {label!r}")
        seen_labels.add(label)

        kind = _require_nonempty_str(entry.get("type"), "type", where=where)
        if kind not in ASSERTER_TYPES:
            raise WriterRegistryError(
                f"writer registry: {where} ({label!r}) type {kind!r} is not one of "
                f"{sorted(ASSERTER_TYPES)}"
            )

        identity_fields: dict[str, object] = {
            k: entry[k] for k in ("iss", "sub", "provider_ids") if k in entry
        }
        key = asserter_identity_key(identity_fields)
        if not key:
            raise WriterRegistryError(
                f"writer registry: {where} ({label!r}) carries no derivable identity "
                "key (needs 'iss' with 'sub', or 'iss' with 'provider_ids' "
                "entra_tid and entra_oid)"
            )
        if key in seen_keys:
            raise WriterRegistryError(
                f"writer registry: duplicate identity key {key!r} ({label!r})"
            )
        seen_keys.add(key)
        writers.append(WriterEntry(label=label, kind=kind, identity_key=key))

    return WriterRegistry(version=SUPPORTED_REGISTRY_VERSION, writers=tuple(writers))


def load_writer_registry(path: Path) -> WriterRegistry:
    """Load + validate the registry at *path*.

    A missing file returns an EMPTY registry (not an error): an
    unconfigured knowledge base labels no writers. A file that exists but is
    malformed raises :class:`WriterRegistryError`.
    """
    try:
        raw = read_file(path)
        if raw is None:
            return WriterRegistry(version=SUPPORTED_REGISTRY_VERSION)
        text = raw.decode("utf-8")
    except OSError as exc:
        raise WriterRegistryError(f"writer registry: could not read {path} ({exc})") from exc
    return parse_writer_registry(text)


# ---------------------------------------------------------------------------
# Principals (version 2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Link:
    """One identity key linked to a principal, valid from ``valid_from``.

    ``valid_from=None`` means "since always" (a version-1 entry, or a link the
    operator never dated). ``revoked_at`` ends the link (installations only).
    """

    identity_key: tuple[str, ...]
    principal_id: str
    valid_from: datetime | None = None
    revoked_at: datetime | None = None


@dataclass(frozen=True)
class Principal:
    """A known person or service. A label and a set of links, never a grant.

    ``kind`` is a :class:`~athenaeum.access.vocab.PrincipalKind` value.
    ``owner`` is the owning person's id, set for services only.
    ``asserter_type`` keeps a version-1 entry's original ``type``.
    """

    id: str
    label: str
    kind: str
    owner: str | None = None
    asserter_type: str | None = None

    @property
    def grant_id(self) -> str:
        """The id a grant and the policy's ``operator`` name this principal by.

        The registry file lists a bare id (``ada``); the policy grammar names the
        same principal ``person:ada`` or ``service:ada``. An id that already
        carries a prefix is kept as it is. A caller is resolved to this spelling,
        and the migration writes it, so the two cannot differ.
        """
        return self.id if ":" in self.id else f"{self.kind}:{self.id}"


@dataclass(frozen=True)
class PrincipalRegistry:
    """Loaded, validated principals plus their append-only links."""

    version: int
    principals: tuple[Principal, ...] = ()
    links: tuple[Link, ...] = ()

    def get(self, principal_id: str) -> Principal | None:
        """The principal with *principal_id*, or ``None``."""
        for principal in self.principals:
            if principal.id == principal_id:
                return principal
        return None

    def identity_keys(self, principal_id: str) -> tuple[tuple[str, ...], ...]:
        """Every key ever linked to *principal_id*, in file order."""
        return tuple(link.identity_key for link in self.links if link.principal_id == principal_id)

    def resolve(
        self, identity_key: tuple[str, ...], at: datetime | None = None
    ) -> Principal | None:
        """The principal *identity_key* resolved to as of *at*; see :meth:`_resolve_at`."""
        return self._resolve_at(identity_key, at)

    def _resolve_at(
        self, identity_key: tuple[str, ...], at: datetime | None = None
    ) -> Principal | None:
        """The principal *identity_key* resolved to as of *at* (default: now).

        Of the links for the key already started at *at*, the latest wins; if
        that link is revoked at *at* the answer is ``None`` (no fallback to an
        older link). A link added with a later ``valid_from`` therefore never
        changes the answer for an earlier *at*. A naive *at* is read as UTC.
        """
        if not identity_key:
            return None
        key = tuple(identity_key)
        when = _utc(at) if at is not None else datetime.now(UTC)
        best: Link | None = None
        for link in self.links:
            if link.identity_key != key:
                continue
            start = link.valid_from or _MIN_TIME
            if start > when:
                continue
            if best is None or start >= (best.valid_from or _MIN_TIME):
                best = link
        if best is None or (best.revoked_at is not None and best.revoked_at <= when):
            return None
        return self.get(best.principal_id)

    def resolve_asserter(
        self, asserter: dict[str, object] | None, at: datetime | None = None
    ) -> Principal | None:
        """Resolve an ``asserter`` block by its :func:`asserter_identity_key`.

        An asserter whose ``iss`` is a reserved namespace (``install``, ``ldap``)
        never resolves: those keys are made only by the registry's own
        installation and LDAP links, so a self-declared block cannot borrow them.
        """
        key = asserter_identity_key(asserter)
        if key and key[0] in _RESERVED_ISS:
            return None
        return self._resolve_at(key, at)

    def with_link(
        self,
        principal_id: str,
        identity_key: tuple[str, ...],
        valid_from: datetime,
        *,
        now: datetime | None = None,
    ) -> PrincipalRegistry:
        """A new registry with one more link; the existing links are untouched.

        Append-only through this API: *valid_from* may not be earlier than the
        current time (*now*, default the current UTC time), and must be later
        than every existing link for the same key. A link added here therefore
        cannot change what any past timestamp resolves to. This guards the API
        only: hand-editing the principals file is a local manage-identities act
        on the machine that holds the store, and can change history.
        """
        if self.get(principal_id) is None:
            raise PrincipalsError(f"principals: unknown principal {principal_id!r}")
        if not identity_key:
            raise PrincipalsError("principals: a link needs a non-empty identity key")
        start = _utc(valid_from)
        current = _utc(now) if now is not None else datetime.now(UTC)
        if start < current:
            raise PrincipalsError(
                f"principals: links are append-only; a new link cannot start in the past "
                f"({start.isoformat()} is before {current.isoformat()})"
            )
        for link in self.links:
            if link.identity_key == tuple(identity_key) and (link.valid_from or _MIN_TIME) >= start:
                raise PrincipalsError(
                    f"principals: links are append-only; a link for {tuple(identity_key)!r} "
                    f"already starts at or after {start.isoformat()}"
                )
        return replace(
            self,
            links=(*self.links, Link(tuple(identity_key), principal_id, start)),
        )


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _parse_time(value: Any, field_name: str, *, where: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _utc(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, str) and value.strip():
        try:
            return _utc(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
        except ValueError:
            pass
    raise PrincipalsError(f"principals: {where} has an unparseable {field_name!r} ({value!r})")


def _str_field(entry: dict[str, Any], name: str, *, where: str) -> str:
    value = entry.get(name)
    if not isinstance(value, str) or not value.strip():
        raise PrincipalsError(f"principals: {where} has a missing/empty {name!r} field")
    return value.strip()


# ``iss`` values the registry itself uses as key namespaces; an OIDC identity
# may not claim them, or it would collide with an installation or LDAP link.
_RESERVED_ISS = frozenset({"install", "ldap"})


def _identity_key(raw: Any, *, where: str) -> tuple[str, ...]:
    if not isinstance(raw, dict):
        raise PrincipalsError(f"principals: {where} must be a mapping")
    if "ldap" in raw:
        ldap = raw["ldap"]
        base = ldap.get("base") if isinstance(ldap, dict) else None
        uid = ldap.get("uid") if isinstance(ldap, dict) else None
        if not (isinstance(base, str) and base.strip() and isinstance(uid, str) and uid.strip()):
            raise PrincipalsError(f"principals: {where} ldap identity needs non-empty base and uid")
        return ("ldap", base.strip(), uid.strip())
    key = asserter_identity_key({k: raw[k] for k in ("iss", "sub", "provider_ids") if k in raw})
    if not key:
        raise PrincipalsError(
            f"principals: {where} carries no derivable identity key (needs 'iss' with 'sub' "
            "or Entra 'provider_ids', or an 'ldap' mapping)"
        )
    if key[0] in _RESERVED_ISS:
        raise PrincipalsError(
            f"principals: {where} iss {key[0]!r} is reserved for the registry's own "
            "installation and ldap identities"
        )
    return key


def _fingerprint(entry: dict[str, Any], *, where: str) -> str:
    fp = _str_field(entry, "fingerprint", where=where)
    if not _FINGERPRINT_RE.match(fp):
        raise PrincipalsError(
            f"principals: {where} fingerprint {fp!r} is not of the form 'SHA256:<base64>'"
        )
    return fp


def _entries(raw: dict[str, Any], section: str) -> list[dict[str, Any]]:
    value = raw.get(section)
    if value is None:
        return []
    if not isinstance(value, list):
        raise PrincipalsError(f"principals: {section!r} must be a list")
    for idx, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise PrincipalsError(f"principals: {section}[{idx}] must be a mapping")
    return value


def _load_doc(text: str) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PrincipalsError(f"principals: invalid YAML ({exc})") from exc
    if raw is None:
        raise PrincipalsError("principals: empty document")
    if not isinstance(raw, dict):
        raise PrincipalsError(
            f"principals: top-level document must be a mapping (got {type(raw).__name__})"
        )
    return raw


def upgrade_writer_registry(registry: WriterRegistry) -> PrincipalRegistry:
    """Upgrade a loaded version-1 registry to principals, in memory.

    Each writer becomes a principal whose id and label are the writer's label;
    ``person`` maps to a person, ``software_agent`` to an agent and
    ``organization`` to a person with ``asserter_type="organization"``. A
    version-1 entry carries no owner, so none becomes a ``service``.

    An entry whose ``iss`` is a reserved namespace (``install``, ``ldap``) is
    refused with :class:`WriterRegistryError`, exactly as a version-2 identity
    is: an upgraded link would otherwise skip every installation and LDAP check.
    """
    for w in registry.writers:
        if w.identity_key and w.identity_key[0] in _RESERVED_ISS:
            raise WriterRegistryError(
                f"writer registry: {w.label!r} iss {w.identity_key[0]!r} is reserved for "
                "the registry's own installation and ldap identities"
            )
    kinds = {"software_agent": PrincipalKind.AGENT.value}
    principals = tuple(
        Principal(
            id=w.label,
            label=w.label,
            kind=kinds.get(w.kind, PrincipalKind.PERSON.value),
            asserter_type=w.kind,
        )
        for w in registry.writers
    )
    links = tuple(Link(w.identity_key, w.label) for w in registry.writers)
    return PrincipalRegistry(version=PRINCIPALS_VERSION, principals=principals, links=links)


def parse_principals(text: str) -> PrincipalRegistry:
    """Parse + validate ``principals.yaml`` text (version 2, or a version-1 registry).

    Raises :class:`PrincipalsError` naming the defect: bad YAML, a wrong
    version, a duplicate id, a service without an ``owner`` (or whose owner is
    not a listed person), an installation with a malformed fingerprint, an
    unknown ``person`` or ``accepted_by``, a ``revoked_at`` not after
    ``valid_from``, an unparseable time, or two links for one key that start at
    the same instant. A version-1 document is validated by the legacy parser
    (:class:`WriterRegistryError`) and upgraded.
    """
    raw = _load_doc(text)
    version = raw.get("version")
    if version == SUPPORTED_REGISTRY_VERSION:
        return upgrade_writer_registry(parse_writer_registry(text))
    if version != PRINCIPALS_VERSION:
        raise PrincipalsError(
            f"principals: unsupported version {version!r} "
            f"(expected {PRINCIPALS_VERSION}, or the legacy {SUPPORTED_REGISTRY_VERSION})"
        )

    principals: list[Principal] = []
    links: list[Link] = []
    ids: set[str] = set()

    def add(entry: dict[str, Any], kind: str, where: str, owner: str | None) -> None:
        pid = _str_field(entry, "id", where=where)
        if pid in ids:
            raise PrincipalsError(f"principals: duplicate id {pid!r}")
        ids.add(pid)
        label = entry.get("label")
        label = label.strip() if isinstance(label, str) and label.strip() else pid
        principals.append(Principal(id=pid, label=label, kind=kind, owner=owner))
        raw_ids = entry.get("identities")
        if raw_ids is None:
            raw_ids = []
        if not isinstance(raw_ids, list):
            raise PrincipalsError(f"principals: {where} 'identities' must be a list")
        for j, ident in enumerate(raw_ids):
            iwhere = f"{where}.identities[{j}]"
            key = _identity_key(ident, where=iwhere)
            valid_from = _parse_time(ident.get("valid_from"), "valid_from", where=iwhere)
            # An identity can be ended in place, as an installation can: from
            # ``revoked_at`` on it resolves to nobody.
            revoked_at = _parse_time(ident.get("revoked_at"), "revoked_at", where=iwhere)
            if revoked_at is not None and valid_from is not None and revoked_at <= valid_from:
                raise PrincipalsError(f"principals: {iwhere} revoked_at must be after valid_from")
            links.append(Link(key, pid, valid_from, revoked_at))

    for idx, entry in enumerate(_entries(raw, "people")):
        add(entry, PrincipalKind.PERSON.value, f"people[{idx}]", None)
    person_ids = set(ids)
    for idx, entry in enumerate(_entries(raw, "services")):
        where = f"services[{idx}]"
        owner = _str_field(entry, "owner", where=where)
        if owner not in person_ids:
            raise PrincipalsError(f"principals: {where} owner {owner!r} is not a listed person")
        add(entry, PrincipalKind.SERVICE.value, where, owner)

    seen_fps: set[str] = set()
    for idx, entry in enumerate(_entries(raw, "installations")):
        where = f"installations[{idx}]"
        fp = _fingerprint(entry, where=where)
        if fp in seen_fps:
            raise PrincipalsError(f"principals: duplicate installation fingerprint {fp!r}")
        seen_fps.add(fp)
        person = _str_field(entry, "person", where=where)
        accepted_by = _str_field(entry, "accepted_by", where=where)
        for field_name, value in (("person", person), ("accepted_by", accepted_by)):
            if value not in person_ids:
                raise PrincipalsError(
                    f"principals: {where} {field_name} {value!r} is not a listed person"
                )
        _str_field(entry, "label", where=where)
        valid_from = _parse_time(entry.get("valid_from"), "valid_from", where=where)
        if valid_from is None:
            raise PrincipalsError(f"principals: {where} has a missing 'valid_from' field")
        revoked_at = _parse_time(entry.get("revoked_at"), "revoked_at", where=where)
        if revoked_at is not None and revoked_at <= valid_from:
            raise PrincipalsError(f"principals: {where} revoked_at must be after valid_from")
        links.append(Link(("install", fp), person, valid_from, revoked_at))

    starts: set[tuple[tuple[str, ...], datetime]] = set()
    for link in links:
        marker = (link.identity_key, link.valid_from or _MIN_TIME)
        if marker in starts:
            raise PrincipalsError(
                f"principals: two links for {link.identity_key!r} start at the same time"
            )
        starts.add(marker)

    return PrincipalRegistry(
        version=PRINCIPALS_VERSION, principals=tuple(principals), links=tuple(links)
    )


def load_principals(path: Path) -> PrincipalRegistry:
    """Load + validate the principals file at *path*.

    A missing file is an EMPTY registry; a malformed one raises
    :class:`PrincipalsError`. A version-1 writer registry is upgraded.
    """
    try:
        raw = read_file(path)
        if raw is None:
            return PrincipalRegistry(version=PRINCIPALS_VERSION)
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PrincipalsError(f"principals: could not read {path} ({exc})") from exc
    return parse_principals(text)


def load_configured_principals(
    store: storage.StorageFacade, config: dict[str, Any] | None = None
) -> PrincipalRegistry:
    """Load the registry at the path :func:`resolve_principals_path` names for *store*.

    A caller that holds only the knowledge-root folder, because no store is open yet (the
    store's own authorizer, the arrival check), loads
    ``load_principals(resolve_principals_path(root, config))`` itself.
    """
    return load_principals(resolve_principals_path(store.directory(), config))
