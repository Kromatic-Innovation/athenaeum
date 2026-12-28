# SPDX-License-Identifier: Apache-2.0
"""Write the first ``access:`` policy from today's settings (athenaeum#3303).

Layering: L3 (access). Imports the standard library, the access package's own
modules, :mod:`athenaeum.models`, :mod:`athenaeum.config`,
:mod:`athenaeum.store_access`, :mod:`athenaeum.access.serve_auth` and the storage facade.

An install that predates the ``access:`` block decides reads in several places:
the process-wide ``serve.audience`` pin, a page's ``access:`` level and
``audience:`` roles, the ``serve.auth.allowed_identities`` and
``serve.auth.allowed_clients`` allow-lists, and each store's ``_store/access.yaml``.
:func:`plan_migration` turns them into one policy block, the storage locations
that policy needs and the page moves that fill them, and then **proves** the
result reads nothing that was not readable before. :func:`apply_migration`
writes the block and moves the pages.

Mappings
--------
* Each audience role becomes explicit ``person:<id>`` / ``service:<id>`` grants, to the
  mapped principals that hold that role today, on the locations that hold pages tagged
  with it. No grant names a directory group, because a group is resolved against the
  live directory and the check could not bound who is in it. A restricted page moves to
  the location named for its audience set. A page with no tag, or a tag the reader does
  not understand, moves to the owner-only ``unclassified`` location (audience-using
  installs only). A page an operator marked ``internal``, ``confidential`` or
  ``personal`` with no audience moves to the owner-only ``owner-only`` location.
  ``access: open`` pages move to the ``shared`` location, which every allow-listed identity
  reads; the default wiki (``main``) is then owner-only, so a page compiled into it later
  is readable by no identity until it is routed (a non-audience install keeps identities
  on ``main``, since it serves the whole corpus today).
* A ``serve.auth.allowed_identities`` entry maps to a registry principal. An email
  maps only through a registry person that lists it with ``email_verified: true``;
  a ``sub`` value maps through the registry link ``(serve.auth.issuer, sub)``. An
  entry that maps to nobody is reported and gets no grant.
* ``serve.auth.allowed_clients`` becomes ``hosts:``.
* ``_store/access.yaml`` roles become grants on that store's location.

Safety
------
:func:`check_read_sets` evaluates, for every known principal and every page, the
old rule and the new policy (through :func:`athenaeum.access.decide`), and fails
if any page is readable after that was not readable before. The plan never reports
success otherwise, and :func:`apply_migration` refuses a plan that failed it, then
checks the layout it actually produced.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from athenaeum import storage
from athenaeum.access.decision import AccessContext, decide
from athenaeum.access.policy import POLICY_VERSION, PolicyError, compile_policy
from athenaeum.access.principals import (
    Link,
    Principal,
    PrincipalRegistry,
    PrincipalsError,
    load_configured_principals,
)
from athenaeum.access.serve_auth import ServeAuthError, normalize_clients, normalize_identities
from athenaeum.access.vocab import Channel, IdentityProof, PrincipalKind, Right
from athenaeum.config import resolve_principals_path
from athenaeum.models import (
    ACCESS_LEVELS,
    effective_audience,
    parse_access,
    parse_frontmatter,
)
from athenaeum.serve_settings import resolve_serve_profile
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    BackendKeyError,
    PageLocator,
    StorageConfigError,
    StoreKey,
    available_adapters,
    load_config,
    local,
    open_store,
    read_file,
    resolve_locator_surfaces,
    route_for,
    route_for_sensitivity_class,
)
from athenaeum.store_access import StoreDeclaration, StoreDeclarationInvalid, load_store_declaration

__all__ = [
    "ApplyResult",
    "CheckResult",
    "CheckRow",
    "MigrationPlan",
    "MigrationRefused",
    "Move",
    "PageInfo",
    "Subject",
    "Unmapped",
    "apply_migration",
    "check_read_sets",
    "plan_migration",
]

#: The location (and store) that keeps the pages already in the default wiki.
MAIN_STORE = "main"
#: Where an audience-using install keeps the pages every allow-listed identity reads.
SHARED = "shared"
#: The owner-only location for pages nobody classified.
UNCLASSIFIED = "unclassified"
#: The owner-only location for pages explicitly restricted without an audience.
OWNER_ONLY = "owner-only"
#: Where a created location lives, relative to the knowledge root.
LOCATIONS_DIR = "locations"
#: The cache-dir area that holds move records; the apply keeps the config it replaced there,
#: in files named ``access-migrate-<id>.*``.
RECORD_AREA = "storage_moves"

_FULL_ROLE = "full"
_READER_ROLE = "reader"
_SLUG = re.compile(r"[^a-z0-9._-]+")
_DECLARATION_RIGHTS = {"read": Right.READ, "propose": Right.PROPOSE, "compile": Right.COMPILE}


class MigrationRefused(ValueError):
    """The migration cannot proceed; the message says why."""


# -- the records the plan is made of ---------------------------------------------


@dataclass(frozen=True)
class PageInfo:
    """One page: where it lives now and what its frontmatter says.

    ``key`` is the locator key (a bare file name on the default wiki, else
    ``<surface>/<relative path>``), ``surface`` the location it lives on and ``name``
    its path relative to that location's root.
    """

    key: str
    surface: str
    name: str
    meta: Mapping[str, Any]


@dataclass(frozen=True)
class Move:
    """One page the apply moves between locations."""

    key: str
    name: str
    src: str
    dst: str


@dataclass(frozen=True)
class Unmapped:
    """A setting entry that could not be turned into a grant, and why."""

    entry: str
    source: str
    reason: str


@dataclass(frozen=True)
class Subject:
    """A known principal the checker evaluates.

    ``label`` is ``owner`` or ``person:<id>`` / ``service:<id>``; ``groups`` are the
    groups the checker puts the principal in (empty for every subject except the
    probe that is a member of every group the policy mentions); ``before`` is today's
    rule for this principal.
    """

    label: str
    is_owner: bool
    groups: tuple[str, ...]
    before: Callable[[PageInfo], bool]


@dataclass(frozen=True)
class CheckRow:
    """The before and after read sets of one principal."""

    subject: str
    before: int
    after: int
    widened: tuple[str, ...]
    narrowed: tuple[str, ...]
    #: The policy grants to this subject by a name no caller resolves to, so the
    #: grant would never be honoured (checked only when a registry is given).
    unmatched: bool = False


@dataclass(frozen=True)
class CheckResult:
    """The outcome of :func:`check_read_sets`: ``ok`` means no row widened or is unmatched."""

    rows: tuple[CheckRow, ...]

    @property
    def ok(self) -> bool:
        return all(not row.widened and not row.unmatched for row in self.rows)


@dataclass(frozen=True)
class MigrationPlan:
    """Everything :func:`apply_migration` will do, and the proof that it widens nothing."""

    nothing_to_do: bool
    audience_using: bool
    block: Mapping[str, Any]
    adapters: Mapping[str, Mapping[str, Any]]
    moves: tuple[Move, ...]
    unmapped: tuple[Unmapped, ...]
    notes: tuple[str, ...]
    check: CheckResult
    #: Page key to the location the plan puts it on.
    layout: Mapping[str, str] = field(default_factory=dict)
    #: Page key to the page, for the post-apply re-check.
    pages: tuple[PageInfo, ...] = ()
    subjects: tuple[Subject, ...] = ()

    @property
    def can_apply(self) -> bool:
        return not self.nothing_to_do and self.check.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "nothing_to_do": self.nothing_to_do,
            "audience_using": self.audience_using,
            "access": _plain(self.block),
            "storage_adapters": _plain(self.adapters),
            "moves": [{"page": m.key, "from": m.src, "to": m.dst} for m in self.moves],
            "unmapped": [
                {"entry": u.entry, "source": u.source, "reason": u.reason} for u in self.unmapped
            ],
            "notes": list(self.notes),
            "read_set_check": {
                "ok": self.check.ok,
                "principals": [
                    {
                        "principal": r.subject,
                        "before": r.before,
                        "after": r.after,
                        "widened": list(r.widened),
                        "narrowed": list(r.narrowed),
                    }
                    for r in self.check.rows
                ],
            },
            "can_apply": self.can_apply,
        }

    def render(self) -> str:
        """The plan as text for an operator."""
        if self.nothing_to_do:
            return (
                "nothing to migrate: no audience, allow-list, client list or store "
                "declaration is set in athenaeum.yaml, so the install behaves as before. "
                "Nothing was changed.\n"
                "A pin or an allow-list passed only as `athenaeum serve` flags or "
                "environment variables (in a service unit, for example) is not in the "
                "file and cannot be seen from here. If `athenaeum serve` sent you here "
                "and this is one owner serving their own remote identity, write the "
                "policy by hand: see 'Single owner, one remote identity' in "
                "docs/guides/access-migration.md.\n"
            )
        lines = ["access migrate plan", ""]
        lines.append(f"audience-using install: {'yes' if self.audience_using else 'no'}")
        if self.adapters:
            lines.append(f"locations to create ({len(self.adapters)}):")
            lines += [
                f"  {name}  ({spec['surface_root']})"
                for name, spec in sorted(self.adapters.items())
            ]
        by_dst: dict[str, int] = {}
        for move in self.moves:
            by_dst[move.dst] = by_dst.get(move.dst, 0) + 1
        lines.append(f"page moves: {len(self.moves)}")
        lines += [f"  {n} page(s) -> {dst}" for dst, n in sorted(by_dst.items())]
        for move in self.moves:
            lines.append(f"    move {move.key}  {move.src} -> {move.dst}")
        lines.append("")
        lines.append("access block to write:")
        lines += [
            "  " + line for line in yaml.safe_dump(_plain(self.block), sort_keys=False).splitlines()
        ]
        if self.unmapped:
            lines.append(f"unmapped entries ({len(self.unmapped)}; they get no grant):")
            lines += [f"  {u.entry}  [{u.source}]: {u.reason}" for u in self.unmapped]
        if self.notes:
            lines.append("notes:")
            lines += [f"  - {note}" for note in self.notes]
        lines.append("")
        lines.append("read-set check (after must be a subset of before):")
        for row in self.check.rows:
            lines.append(
                f"  {row.subject}: before {row.before} page(s), after {row.after}, "
                f"widened {len(row.widened)}, narrowed {len(row.narrowed)}"
            )
        verdict = "PASS: nothing becomes readable that was not before."
        if not self.check.ok:
            verdict = "FAIL: --apply is refused; some page would become readable."
        unmatched = [row.subject for row in self.check.rows if row.unmatched]
        if unmatched:
            verdict = (
                "FAIL: --apply is refused; the policy grants to "
                + ", ".join(unmatched)
                + ", a name no caller in the principals registry resolves to, so the "
                "grant would never be honoured."
            )
        lines.append(verdict)
        return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class ApplyResult:
    """What :func:`apply_migration` did."""

    record_id: str
    moved: int
    config_path: str
    previous_config: str
    snapshots: tuple[str, ...]


# -- reading today's settings ----------------------------------------------------


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _section(config: Mapping[str, Any] | None, *path: str) -> Any:
    node: Any = config
    for step in path:
        if not isinstance(node, Mapping):
            return None
        node = node.get(step)
    return node


def _audience_roles(config: Mapping[str, Any] | None) -> frozenset[str] | None:
    """The ``serve.audience`` roles written in the config file, or ``None`` when unset.

    Read from the file only: an environment variable or a flag pins one process, and a
    policy written from them would depend on where the command ran.
    """
    raw = _section(config, "serve", "audience")
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple, set)):
        return None
    roles = frozenset(v.strip().lower() for v in raw if isinstance(v, str) and v.strip())
    return roles or None


# The ``access:`` levels that are owner-only (everything but ``open``).
_OWNER_ONLY_LEVELS = frozenset(ACCESS_LEVELS) - {"open"}


def _normalize_roles(values: Any) -> set[str]:
    if not isinstance(values, (list, tuple, set)):
        return set()
    return {v.strip().lower() for v in values if isinstance(v, str) and v.strip()}


def _served_audience(config: Mapping[str, Any] | None) -> set[str] | None:
    """The role set the removed ``serve.audience`` pin resolved to: environment, then file.

    ``ATHENAEUM_AUDIENCE`` (comma-separated) wins over ``serve.audience``; ``None`` when
    neither names a role. Kept here, read-only, so the migrator can still see the old
    settings; the server itself no longer reads them.
    """
    env = os.environ.get("ATHENAEUM_AUDIENCE")
    if env is not None:
        return _normalize_roles(env.split(",")) or None
    raw = _section(config, "serve", "audience")
    if isinstance(raw, str):
        return _normalize_roles(raw.split(",")) or None
    return _normalize_roles(raw) or None


def _pin_outside_the_file(config: Mapping[str, Any] | None) -> str | None:
    """Why the served audience may differ from ``serve.audience`` in the file, or ``None``.

    The server resolves its audience from ``--audience``, then ``ATHENAEUM_AUDIENCE``, then
    the file. A flag cannot be seen from here. An ``ATHENAEUM_AUDIENCE`` that names roles
    other than the file's is refused by the caller; a remote profile with no file pin can
    only be serving under a pin set somewhere else, because it refuses to start without one.
    """
    try:
        profile = resolve_serve_profile(dict(config) if isinstance(config, Mapping) else None)
    except ValueError:
        return "serve.profile does not resolve, so the served audience cannot be read"
    if profile == "remote":
        return "the remote serve profile refuses to start without an audience pin"
    return None


def _slug(text: str) -> str:
    return _SLUG.sub("-", text.lower()).strip("-.") or "x"


def _short(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _audience_location(roles: frozenset[str], taken: dict[str, frozenset[str]]) -> str:
    name = "aud-" + "+".join(_slug(r) for r in sorted(roles))
    if len(name) > 64:
        name = "aud-" + _short("\n".join(sorted(roles)))
    if taken.get(name, roles) != roles:
        name = f"{name}-{_short(chr(10).join(sorted(roles)))}"
    taken[name] = roles
    return name


# -- the principals registry and the email directory -----------------------------


@dataclass(frozen=True)
class _Directory:
    """What the install can tell about who an allow-list entry is."""

    registry: PrincipalRegistry
    #: email (case-folded) -> ``[(principal id, email_verified)]``
    emails: Mapping[str, tuple[tuple[str, bool], ...]]

    def principal_for(self, identity_key: tuple[str, ...]) -> Principal | None:
        """The principal the identity key is linked to now: the latest started, unrevoked link."""
        now = datetime.now(UTC)
        best: Link | None = None
        for link in self.registry.links:
            if link.identity_key != tuple(identity_key):
                continue
            start = link.valid_from or datetime.min.replace(tzinfo=UTC)
            if start > now:
                continue
            if best is None or start >= (best.valid_from or datetime.min.replace(tzinfo=UTC)):
                best = link
        if best is None or (best.revoked_at is not None and best.revoked_at <= now):
            return None
        return self.registry.get(best.principal_id)

    def principal_label(self, principal_id: str) -> str | None:
        principal = self.registry.get(principal_id)
        if principal is None or principal.kind not in (
            PrincipalKind.PERSON.value,
            PrincipalKind.SERVICE.value,
        ):
            return None
        return principal.grant_id


def _load_directory(config: dict[str, Any] | None, store: storage.StorageFacade) -> _Directory:
    try:
        registry = load_configured_principals(store, config)
    except PrincipalsError as exc:
        raise MigrationRefused(f"the principals registry is invalid: {exc}") from exc
    emails: dict[str, list[tuple[str, bool]]] = {}
    principals_path = resolve_principals_path(
        store.directory(), config
    )
    try:
        raw = read_file(principals_path)
        doc = yaml.safe_load(raw.decode("utf-8")) if raw is not None else None
    except (OSError, UnicodeDecodeError, yaml.YAMLError, local.LocalRefusal):
        doc = None
    people = doc.get("people") if isinstance(doc, dict) else None
    for entry in people if isinstance(people, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        listed = entry.get("email")
        for email in (
            [listed] if isinstance(listed, str) else (listed if isinstance(listed, list) else [])
        ):
            if isinstance(email, str) and email.strip():
                verified = entry.get("email_verified") is True
                emails.setdefault(email.strip().casefold(), []).append(
                    (entry["id"].strip(), verified)
                )
    return _Directory(registry, {k: tuple(v) for k, v in emails.items()})


def _map_identities(
    config: dict[str, Any] | None, directory: _Directory
) -> tuple[list[str], list[Unmapped]]:
    """Map ``serve.auth.allowed_identities`` to principal labels; report the rest."""
    raw = _section(config, "serve", "auth", "allowed_identities")
    if isinstance(raw, str):
        raw = raw.split(",")
    if raw is None:
        return [], []
    try:
        entries = sorted(
            normalize_identities(raw if isinstance(raw, (list, tuple, set)) else [raw])
        )
    except ServeAuthError as exc:
        raise MigrationRefused(str(exc)) from exc
    issuer = _section(config, "serve", "auth", "issuer")
    issuer = issuer.strip() if isinstance(issuer, str) else ""
    source = "serve.auth.allowed_identities"
    mapped: list[str] = []
    unmapped: list[Unmapped] = []
    for entry in entries:
        if "@" in entry:
            found = directory.emails.get(entry, ())
            if not found:
                unmapped.append(Unmapped(entry, source, "no registry person lists this email"))
            elif len(found) > 1:
                unmapped.append(
                    Unmapped(entry, source, "more than one registry person lists this email")
                )
            elif not found[0][1]:
                unmapped.append(
                    Unmapped(
                        entry, source, "the registry lists this email without email_verified: true"
                    )
                )
            else:
                label = directory.principal_label(found[0][0])
                if label is None:
                    unmapped.append(Unmapped(entry, source, "the registry has no such person"))
                else:
                    mapped.append(label)
            continue
        if not issuer:
            unmapped.append(
                Unmapped(entry, source, "a sub value needs serve.auth.issuer to name its identity")
            )
            continue
        keys = {
            link.identity_key
            for link in directory.registry.links
            if len(link.identity_key) == 2
            and link.identity_key[0] == issuer
            and link.identity_key[1].casefold() == entry
        }
        # only the link in force now counts, as for a store declaration: a link that is
        # revoked, superseded or not yet valid names nobody
        owners = {p.id for key in keys if (p := directory.principal_for(key)) is not None}
        labels = {label for pid in owners if (label := directory.principal_label(pid)) is not None}
        if len(labels) == 1:
            mapped.append(next(iter(labels)))
        elif labels:
            unmapped.append(
                Unmapped(entry, source, "more than one registry principal is linked to this sub")
            )
        else:
            unmapped.append(
                Unmapped(
                    entry,
                    source,
                    "the registry link for this sub under the issuer is not in force now"
                    if keys
                    else "no registry principal is linked to this sub under the issuer",
                )
            )
    return sorted(set(mapped)), unmapped


def _hosts(config: dict[str, Any] | None) -> tuple[dict[str, dict[str, str]], list[str]]:
    raw = _section(config, "serve", "auth", "allowed_clients")
    if raw is None:
        return {}, []
    if isinstance(raw, str):
        raw = [p.strip() for p in raw.split(",") if p.strip()]
    if not isinstance(raw, (list, tuple)):
        raise MigrationRefused("serve.auth.allowed_clients must be a list or a string")
    try:
        allowed, read_only = normalize_clients(raw)
    except ServeAuthError as exc:
        raise MigrationRefused(str(exc)) from exc
    hosts: dict[str, dict[str, str]] = {}
    for client in sorted(allowed):
        host_id = _slug(client)
        if host_id in hosts:
            host_id = f"{host_id}-{_short(client)}"
        # A client id says nothing about the software behind it, so it is registered as
        # a public client: the weaker claim.
        hosts[host_id] = {"client": client, "type": "public"}
    return hosts, sorted(read_only)


# -- pages -----------------------------------------------------------------------


def _gather_pages(config: dict[str, Any] | None, store: storage.StorageFacade) -> list[PageInfo]:
    knowledge_root = store.directory()
    locator = PageLocator(knowledge_root / "wiki", resolve_locator_surfaces(knowledge_root, config))
    pages: list[PageInfo] = []
    for key, path in locator.iter_pages():
        try:
            raw = read_file(path)
            if raw is None:
                continue
            meta, _ = parse_frontmatter(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError):
            continue
        surface, _, name = key.partition("/") if "/" in key else (DEFAULT_ADAPTER_NAME, "", key)
        pages.append(PageInfo(key, surface, name, meta if isinstance(meta, dict) else {}))
    return pages


def _page_readable_by_audience(page: PageInfo, audience: frozenset[str] | None) -> bool:
    """Today's rule for a served caller pinned to *audience* (``None``: the whole corpus)."""
    if audience is None:
        return True
    roles, public = effective_audience(dict(page.meta))
    return public or bool(audience & roles)


def _audience_rule(audience: frozenset[str] | None) -> Callable[[PageInfo], bool]:
    def rule(page: PageInfo) -> bool:
        return _page_readable_by_audience(page, audience)

    return rule


def _classify(page: PageInfo) -> tuple[str, frozenset[str]]:
    """``(kind, roles)``: ``public``, ``audience``, ``restricted`` or ``untagged``."""
    roles, public = effective_audience(dict(page.meta))
    if public:
        return "public", frozenset(roles)
    if roles:
        return "audience", frozenset(roles)
    if parse_access(dict(page.meta)) in _OWNER_ONLY_LEVELS:
        return "restricted", frozenset()
    return "untagged", frozenset()


# -- the check -------------------------------------------------------------------


def check_read_sets(
    policy_block: Mapping[str, Any],
    pages: Iterable[PageInfo],
    layout: Mapping[str, str],
    subjects: Iterable[Subject],
    registry: PrincipalRegistry | None = None,
) -> CheckResult:
    """Prove the policy reads nothing that was not readable before, for every subject.

    With *registry*, a ``person:`` or ``service:`` subject is evaluated as the
    principal id a live caller linked to it resolves to
    (:attr:`~athenaeum.access.principals.Principal.grant_id`, the spelling the
    authorizer uses), not as its label. A subject the policy grants to under a
    name no registry principal resolves to is ``unmatched`` and fails the check:
    the after set would be reported for a grant nobody could ever use.

    *layout* maps a page key to the location it sits on under the policy. For each
    subject the old rule (``Subject.before``) gives the before set and
    :func:`athenaeum.access.decide` gives the after set. A page in the after set and
    not in the before set is ``widened`` and fails the check; one in the before set
    only is ``narrowed``, which is allowed.
    """
    try:
        policy = compile_policy(policy_block)
    except PolicyError as exc:
        raise MigrationRefused(f"the generated policy is invalid: {exc}") from exc
    page_list = list(pages)
    # A remote subject reaches the store through a client. Today that client must be
    # in ``allowed_clients`` (which became ``hosts:``), so the after set is what the
    # subject reads through ANY registered host: the union over hosts. With no
    # ``hosts:`` block there is no client condition and one unhosted pass is exact.
    host_ids: list[tuple[str | None, str | None]] = [
        (host_id, str(block.get("type", "public")) if isinstance(block, Mapping) else None)
        for host_id, block in sorted(policy.hosts.items())
    ] or [(None, None)]
    rows: list[CheckRow] = []
    live_ids = (
        {principal.grant_id for principal in registry.principals} if registry is not None else None
    )
    granted_to = {grant.to for grant in policy.grants}
    for subject in subjects:
        kind = PrincipalKind.PERSON
        before = {p.key for p in page_list if subject.before(p)}
        after: set[str] = set()
        named = subject.label.startswith(("person:", "service:"))
        # The id a live caller resolves to, or none when the registry has no such principal.
        resolves = not named or live_ids is None or subject.label in live_ids
        unmatched = not resolves and subject.label in granted_to
        for host, client_type in [(None, None)] if subject.is_owner else host_ids:
            ctx = AccessContext(
                policy=policy,
                principal_id=None if subject.is_owner or not resolves else subject.label,
                kind=PrincipalKind.SERVICE if subject.label.startswith("service:") else kind,
                known=resolves,
                active=resolves,
                groups=tuple(subject.groups),
                is_owner=subject.is_owner,
                channel=Channel.HTTP if not subject.is_owner else Channel.CLI,
                host=host,
                client_type=client_type,
                proof=IdentityProof.TOKEN_VERIFIED,
            )
            after |= {
                p.key
                for p in page_list
                if decide(ctx, Right.READ, f"loc:{layout.get(p.key, p.surface)}").allowed
            }
        rows.append(
            CheckRow(
                subject=subject.label,
                before=len(before),
                after=len(after),
                widened=tuple(sorted(after - before)),
                narrowed=tuple(sorted(before - after)),
                unmatched=unmatched,
            )
        )
    return CheckResult(tuple(rows))


# -- the plan --------------------------------------------------------------------


def _vault_class_conflicts(config: dict[str, Any] | None) -> list[str]:
    """One line per vault location holding classes whose read policies differ.

    The removed ``serve.audience`` pin applied a class-level read check to vault values;
    the new policy grants per storage location and has no such rule, so a location
    holding classes the pin kept apart would become readable in full by whoever holds a
    grant on it. A class with no read policy counts as ``open``: every caller read it.
    A class that is discarded, and a class no rule places, are left out. An invalid
    sensitivity or storage rule refuses, because the check could not be made.
    """
    # athenaeum.sensitivity imports the storage package, so it is resolved at call time.
    sensitivity = importlib.import_module("athenaeum.sensitivity")
    try:
        classes = sensitivity.available_classes(config)
    except sensitivity.SensitivityConfigError as exc:
        # Fail closed: which classes share a vault cannot be shown without them.
        raise MigrationRefused(
            f"the sensitivity configuration is invalid ({exc}), so the plan cannot show "
            "that no vault location holds classes with different read audiences; fix it "
            "and run the migration again"
        ) from exc
    by_vault: dict[str, dict[str, Any]] = {}
    shown: dict[str, str] = {}
    for name in sorted(classes):
        policy = classes[name].read_policy
        try:
            decision = route_for_sensitivity_class(name, config) or route_for(name, config=config)
        except StorageConfigError as exc:
            raise MigrationRefused(
                f"sensitivity class {name!r} has an invalid storage rule ({exc}), so the "
                "plan cannot show which vault location holds its values; fix it and run "
                "the migration again"
            ) from exc
        if decision.rule is None:
            continue
        # A class with no read policy (a built-in class the configuration does not
        # redefine) was readable by every caller, exactly like an ``open`` one.
        rule: Any = (
            "open"
            if policy is None or policy.access.strip().lower() == "open"
            else frozenset(_normalize_roles(list(policy.audience)))
        )
        shown[name] = (
            "no read policy, read by every caller"
            if policy is None
            else "open"
            if rule == "open"
            else "audience [" + ", ".join(sorted(rule)) + "]"
        )
        for target in decision.targets:
            by_vault.setdefault(target, {})[name] = rule

    lines = []
    for vault in sorted(by_vault):
        members = by_vault[vault]
        if len(set(members.values())) < 2:
            continue
        held = "; ".join(f"{n} ({shown[n]})" for n in sorted(members))
        lines.append(f"vault {vault!r} holds classes with different read audiences: {held}")
    return lines


def _declaration_for(
    root: Path, name: str, notes: list[str]
) -> StoreDeclaration | StoreDeclarationInvalid | None:
    try:
        found = load_store_declaration(root)
    except local.LocalRefusal:
        notes.append(f"the declaration of {name} could not be read; {name} is owner-only")
        return StoreDeclarationInvalid(())
    return found


def plan_migration(config: dict[str, Any] | None, store: storage.StorageFacade) -> MigrationPlan:
    """Plan the migration of the store *store* names under *config*. Read-only; writes nothing."""
    existing = _section(config, "access")
    carried: dict[str, Any] = {}
    if isinstance(existing, Mapping):
        if "version" in existing:
            raise MigrationRefused(
                "athenaeum.yaml already has an access: block with a version; it is already "
                "migrated, and the policy is changed by editing it"
            )
        extra = sorted(set(existing) - {"principals"})
        if extra:
            raise MigrationRefused(f"access: carries {', '.join(extra)} without a version")
        if existing.get("principals"):
            carried["principals"] = existing["principals"]
    elif existing is not None:
        raise MigrationRefused("access: in athenaeum.yaml is not a mapping")

    notes: list[str] = []
    audience = _audience_roles(config)
    served = _served_audience(config)
    if served is not None and frozenset(served) != audience:
        raise MigrationRefused(
            "ATHENAEUM_AUDIENCE pins this process to "
            + ",".join(sorted(served))
            + " but serve.audience in athenaeum.yaml says "
            + (",".join(sorted(audience)) if audience else "nothing")
            + "; a policy written from the environment would depend on where the command "
            "ran. Write the audience the server runs with to serve.audience and re-run"
        )
    knowledge_root = store.directory()
    directory = _load_directory(config, store)
    identities, unmapped = _map_identities(config, directory)
    hosts, read_only_clients = _hosts(config)
    pages = _gather_pages(config, store)
    adapters = available_adapters(config)
    if MAIN_STORE in adapters:
        raise MigrationRefused(
            f"a storage location named {MAIN_STORE!r} already exists; the policy uses that "
            "name for the default wiki's store, so rename the location before migrating"
        )
    # A surface whose adapter has ``recallable: false`` is dropped from every recall, so a
    # served identity reads none of its pages today: no read is granted there and its pages
    # are not counted as already readable.
    non_recallable = {
        name
        for name, adapter in adapters.items()
        if name != DEFAULT_ADAPTER_NAME and not adapter.corpus_policy.recallable
    }

    # -- surfaces and their declarations
    surface_names = sorted({*adapters, *(p.surface for p in pages)} - {DEFAULT_ADAPTER_NAME})
    declarations: dict[str, StoreDeclaration | StoreDeclarationInvalid] = {}
    for name in [DEFAULT_ADAPTER_NAME, *surface_names]:
        adapter = adapters.get(name)
        if adapter is None:
            continue
        found = _declaration_for(adapter.resolve_root(knowledge_root), name, notes)
        if found is not None:
            declarations[name] = found

    audience_tagged = any(effective_audience(dict(p.meta))[0] for p in pages)
    # With no pin in the file, the audience the server runs with is unknown when pages
    # carry audience tags (an operator who tags pages pins a served process somewhere) or
    # when something else shows a pin is set outside the file. The plan then takes the
    # reading every possible pin allows: only the pages every audience reads.
    elsewhere = _pin_outside_the_file(config) if audience is None else None
    pin_unknown = audience is None and (audience_tagged or elsewhere is not None)
    audience_using = audience is not None or audience_tagged or pin_unknown
    if not (
        audience_using
        or identities
        or unmapped
        or hosts
        or any(isinstance(d, StoreDeclaration) for d in declarations.values())
    ):
        return MigrationPlan(
            nothing_to_do=True,
            audience_using=False,
            block={},
            adapters={},
            moves=(),
            unmapped=(),
            notes=(),
            check=CheckResult(()),
        )
    # Only a pinned (or possibly pinned) server applied the class audience check; an
    # unpinned one served every class to every caller, so there is nothing to keep apart.
    conflicts = _vault_class_conflicts(config) if audience_using else []
    if conflicts:
        raise MigrationRefused(
            "the new policy grants per storage location and has no class-level read check, so "
            "a per-class read_policy.audience cannot be carried over. "
            + " | ".join(conflicts)
            + ". Route classes with different audiences to separate vault locations "
            "(storage.mapping / storage.routes) and run the migration again. Afterwards grant "
            "each vault location only to the people its classes' audience allowed."
        )
    if audience == frozenset({"owner"}):
        notes.append(
            "serve.audience is the single role 'owner': a remote profile reads it as the whole "
            "corpus, every other profile as an ordinary role. The plan takes the narrower reading."
        )
    if hosts:
        notes.append(
            "hosts are registered but not attached to any store: a store's host condition also "
            "applies to the command line, which names no host. Attach hosts to a store by hand "
            "once the clients that need it are known"
        )

    # -- locations
    taken: dict[str, frozenset[str]] = {}
    moves: list[Move] = []
    layout: dict[str, str] = {p.key: p.surface for p in pages}
    created: dict[str, frozenset[str]] = {}  # audience location -> roles
    needs_owner_only = False
    reserved = {*adapters, MAIN_STORE}
    if audience_using:
        for page in pages:
            if page.surface != DEFAULT_ADAPTER_NAME:
                continue
            kind, roles = _classify(page)
            if kind == "public":
                dst = SHARED
            elif kind == "audience":
                dst = _audience_location(roles, taken)
                created[dst] = roles
            elif kind == "restricted":
                dst = OWNER_ONLY
                needs_owner_only = True
            else:
                dst = UNCLASSIFIED
            if dst in adapters:
                raise MigrationRefused(
                    f"a storage location named {dst!r} already exists; rename it before migrating"
                )
            moves.append(Move(page.key, page.name, page.surface, dst))
            layout[page.key] = dst
    for name in [
        SHARED if audience_using else None,
        UNCLASSIFIED if audience_using else None,
        OWNER_ONLY if needs_owner_only else None,
    ]:
        if name is not None and name in reserved:
            raise MigrationRefused(f"a storage location named {name!r} already exists; rename it")
    new_adapters: dict[str, dict[str, Any]] = {}
    created_names = sorted(created)
    if audience_using:
        created_names += [SHARED, UNCLASSIFIED]
    if needs_owner_only:
        created_names.append(OWNER_ONLY)
    for name in created_names:
        new_adapters[name] = {
            "backing_store": "markdown",
            "surface_root": f"{LOCATIONS_DIR}/{name}",
            "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": True},
        }

    # -- stores
    stores: dict[str, dict[str, Any]] = {MAIN_STORE: {"location": DEFAULT_ADAPTER_NAME}}
    for name in created_names:
        stores[name] = {"location": name}
    for name in surface_names:
        stores[name] = {"location": name}
    store_of = {DEFAULT_ADAPTER_NAME: MAIN_STORE, **{n: n for n in stores if n != MAIN_STORE}}
    #: surfaces a declaration governs: it, not the audience rule, decides who reads there
    governed = set(declarations)
    if audience_using and DEFAULT_ADAPTER_NAME in governed:
        raise MigrationRefused(
            "the default wiki has a _store/access.yaml declaration, so splitting its pages by "
            "audience would take them out from under it; migrate that install by hand"
        )

    # -- grants
    grants: list[dict[str, Any]] = [{"to": "owner", "role": _FULL_ROLE, "on": list(stores)}]
    declared = _declaration_grants(
        declarations, directory, store_of, grants, unmapped, notes, non_recallable
    )
    if read_only_clients:
        # The read-only marker is not carried: each client becomes a plain public host.
        # Identity grants from the allow-list are read only, but a declared role can give
        # propose or compile, and the read-set check evaluates only the read right. So the
        # plan never says the cap is kept; it names who now holds a write right.
        write_rights: dict[str, set[str]] = {}
        for grant in grants[1:]:
            held_rights = {r for r in grant.get("rights", ()) if r != Right.READ.value}
            if held_rights:
                write_rights.setdefault(str(grant["to"]), set()).update(held_rights)
        notes.append(
            "read-only clients (" + ", ".join(read_only_clients) + ") are registered as plain "
            "hosts; the read-only marker is not carried into the policy"
            + (
                ". WARNING: these principals hold a right other than read from a "
                "_store/access.yaml declaration, which the read-only cap does not bound in "
                "the new policy: "
                + "; ".join(
                    f"{who} ({', '.join(sorted(r))})" for who, r in sorted(write_rights.items())
                )
                + ". Review these grants before applying"
                if write_rights
                else "; no declared grant holds a right other than read"
            )
        )

    # today's rule for a served caller; an unknown pin is bounded by a pin no page names,
    # which leaves the pages every audience reads
    served_rule = _audience_rule(frozenset() if pin_unknown else audience)
    # An allow-list entry nobody maps may be any principal a declaration names, so under
    # a pin every principal is bounded by it on a declared store, not only the mapped ones.
    pinned = audience is not None or pin_unknown
    unmapped_served = any(u.source == "serve.auth.allowed_identities" for u in unmapped)
    # The allow-list may also come from the environment or a flag, which cannot be seen
    # here. With no entry in the file at all, any declared principal may be a served one.
    allow_list_in_file = bool(identities) or unmapped_served
    pin_everyone = pinned and bool(governed) and (unmapped_served or not allow_list_in_file)

    def rule_for(
        label: str, base: Callable[[PageInfo], bool], *, served: bool = False
    ) -> Callable[[PageInfo], bool]:
        readable = declared.read.get(label, {})
        pin = served or pin_everyone

        def before(page: PageInfo) -> bool:
            if page.surface in non_recallable:
                return False
            if page.surface in governed:
                declared_ok = readable.get(page.surface, False) or page.surface in declared.everyone
                # A served recall filters every mounted page by the audience pin, a
                # declared store's pages included; a declaration only decides whether
                # the store is mounted. So for an allow-listed identity both must allow.
                return declared_ok and (served_rule(page) if pin else True)
            return base(page)

        return before

    subjects: list[Subject] = [Subject("owner", True, (), lambda _page: True)]
    seen_labels: set[str] = set()
    owner_only_stores = {UNCLASSIFIED, OWNER_ONLY}
    for label in identities:
        seen_labels.add(label)
        subjects.append(Subject(label, False, (), rule_for(label, served_rule, served=True)))
        # every grant names the principal itself: nothing here is resolved against a
        # directory group, so the check below bounds it exactly
        # In an audience-using install ``main`` is owner-only: a page compiled into it
        # later is untagged, and no identity may read it until it is routed.
        home = SHARED if audience_using else MAIN_STORE
        visible = [home] if DEFAULT_ADAPTER_NAME not in governed else []
        # an unknown served audience gets no audience location and no other surface
        if pin_unknown:
            pass
        elif audience is None:
            # an unset audience serves the whole corpus today; the two owner-only
            # locations stay owner-only, which narrows that read
            visible += [n for n in created_names if n not in governed | owner_only_stores]
            visible += [store_of[n] for n in surface_names if n not in governed | non_recallable]
        else:
            visible += [
                n for n, roles in sorted(created.items()) if roles & audience and n not in governed
            ]
        visible = list(dict.fromkeys(visible))
        if visible:
            grants.append({"to": label, "role": _READER_ROLE, "on": visible})
    for label in sorted(set(declared.read) - seen_labels):
        subjects.append(Subject(label, False, (), rule_for(label, lambda _page: False)))
    if non_recallable:
        notes.append(
            "surfaces with recallable: false ("
            + ", ".join(sorted(non_recallable))
            + ") are dropped from every served recall, so no identity is granted read there and "
            "their pages are not counted as readable today"
        )
    if pin_everyone and not allow_list_in_file:
        notes.append(
            "serve.auth.allowed_identities is not set in athenaeum.yaml (it may be supplied by "
            "the environment or a flag, which cannot be seen here), so any principal a "
            "_store/access.yaml names may be a served one: the audience pin bounds every "
            "principal on a declared store, and a declared grant on a page the pin hides fails "
            "the check"
        )
    elif pin_everyone:
        notes.append(
            "an allow-listed entry could not be mapped and may be any principal a "
            "_store/access.yaml names, so the audience pin bounds every principal on a "
            "declared store; a declared grant on a page the pin hides fails the check. Map "
            "or remove the entry and plan again"
        )
    elif identities and governed and pinned:
        notes.append(
            "on a store with a _store/access.yaml, an allow-listed identity reads today only "
            "the pages both its declaration and the audience pin allow; a declared grant that "
            "would show it a page the pin hides fails the check"
        )
    if pin_unknown and identities:
        reason = elsewhere or "pages carry audience: tags"
        notes.append(
            f"serve.audience is not set in athenaeum.yaml, but {reason}, so the audience the "
            "server runs with is unknown here. Identities are granted only the shared "
            "location (the pages every audience reads), which narrows their read. Write the "
            "served audience to serve.audience and re-run to grant its audience locations"
        )
    elif audience is None and identities:
        notes.append(
            "serve.audience is unset, so today every allow-listed identity reads the whole "
            "corpus. The plan assumes no served process pins an audience with --audience or "
            "with ATHENAEUM_AUDIENCE set only in its own environment; if one does, write that "
            "pin to serve.audience and re-run"
        )
    # Subjects no grant names: they prove `everyone` and group grants add nothing. Any
    # other principal reads only what a caller outside the allow-list reads today
    # (what a declaration opens to everyone); a member of every group the policy or
    # the audience mentions has no grant of its own, so it reads no more.
    group_names = sorted(
        {f"group:{r}" for r in (audience or ())}
        | {g for gr in grants for g in [gr["to"]] if str(g).startswith("group:")}
    )
    stranger = rule_for("", lambda _page: False)
    subjects.append(Subject("any-other-principal", False, (), stranger))
    subjects.append(Subject("member-of-every-group", False, tuple(group_names), stranger))

    # -- the block
    roles_block = {
        _FULL_ROLE: [r.value for r in Right],
        _READER_ROLE: [Right.READ.value],
    }
    block: dict[str, Any] = {"version": POLICY_VERSION}
    block.update(carried)
    if hosts:
        block["hosts"] = hosts
    block["stores"] = stores
    block["roles"] = roles_block
    block["grants"] = grants
    # round-trip through YAML, as the config loader will read it
    block = yaml.safe_load(yaml.safe_dump(block, sort_keys=False))
    check = check_read_sets(block, pages, layout, subjects, directory.registry)
    return MigrationPlan(
        nothing_to_do=False,
        audience_using=audience_using,
        block=block,
        adapters=new_adapters,
        moves=tuple(moves),
        unmapped=tuple(unmapped),
        notes=tuple(notes),
        check=check,
        layout=layout,
        pages=tuple(pages),
        subjects=tuple(subjects),
    )


@dataclass
class _Declared:
    """What the store declarations say about reading: who may, by surface."""

    #: principal label -> {surface: may read}
    read: dict[str, dict[str, bool]] = field(default_factory=dict)
    #: surfaces on which every known principal may read
    everyone: set[str] = field(default_factory=set)


def _declaration_grants(
    declarations: Mapping[str, StoreDeclaration | StoreDeclarationInvalid],
    directory: _Directory,
    store_of: Mapping[str, str],
    grants: list[dict[str, Any]],
    unmapped: list[Unmapped],
    notes: list[str],
    non_recallable: Collection[str] = (),
) -> _Declared:
    """Turn each valid declaration's roles into grants and say who may read where.

    Dropped on purpose, and noted: the ``answer`` right (the engine has no such right),
    members that carry a ``purpose``, and the ``read`` right on a surface in
    *non_recallable*.
    """
    out = _Declared()
    held = out.read
    for surface, found in declarations.items():
        if isinstance(found, StoreDeclarationInvalid):
            notes.append(f"the declaration of {surface} is invalid; {surface} stays owner-only")
            continue
        store = store_of.get(surface)
        if store is None:
            continue
        # a declared group is a static member list: each member is granted by name, never
        # through a directory group of the same name, which may hold other people
        group_members: dict[str, list[str]] = {}
        for group in found.groups:
            for principal in group.members:
                found_principal = directory.principal_for(principal.key)
                label = directory.principal_label(found_principal.id) if found_principal else None
                if label is None:
                    unmapped.append(
                        Unmapped(
                            "/".join(principal.key),
                            f"{surface}/_store/access.yaml group {group.name}",
                            "no registry principal is linked to this identity",
                        )
                    )
                else:
                    group_members.setdefault(group.name, []).append(label)
        for role in found.roles:
            rights = sorted(
                {_DECLARATION_RIGHTS[r].value for r in role.rights if r in _DECLARATION_RIGHTS}
            )
            if surface in non_recallable and "read" in rights:
                rights.remove("read")
                notes.append(
                    f"{surface}: role {role.name!r} holds read, but {surface} is not recallable, "
                    "so the read is dropped"
                )
            if "answer" in role.rights:
                notes.append(
                    f"{surface}: role {role.name!r} holds the answer right, which the engine does "
                    "not have; it is dropped"
                )
            if not rights:
                continue
            for member in role.members:
                if member.purpose is not None:
                    notes.append(
                        f"{surface}: a {member.purpose!r} member of role {role.name!r} "
                        "is not migrated"
                    )
                    continue
                if member.kind == "any":
                    grants.append({"to": "everyone", "rights": rights, "on": [store]})
                    if "read" in rights:
                        out.everyone.add(surface)
                    continue
                if member.kind == "group" and member.group:
                    for label in sorted(set(group_members.get(member.group, ()))):
                        grants.append({"to": label, "rights": rights, "on": [store]})
                        if "read" in rights:
                            held.setdefault(label, {})[surface] = True
                    continue
                if member.principal is None:
                    continue
                person = directory.principal_for(member.principal.key)
                label = directory.principal_label(person.id) if person else None
                if label is None:
                    unmapped.append(
                        Unmapped(
                            "/".join(member.principal.key),
                            f"{surface}/_store/access.yaml role {role.name}",
                            "no registry principal is linked to this identity",
                        )
                    )
                    continue
                grants.append({"to": label, "rights": rights, "on": [store]})
                if "read" in rights:
                    held.setdefault(label, {})[surface] = True
    return out


# -- apply -----------------------------------------------------------------------


def _merged_config_text(
    previous: str | None, block: Mapping[str, Any], adapters: Mapping[str, Any]
) -> str:
    """The new ``athenaeum.yaml`` text: the block appended, or the file rewritten to merge a key."""
    text = previous or ""
    try:
        doc = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as exc:
        raise MigrationRefused(f"athenaeum.yaml is not valid YAML: {exc}") from exc
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        raise MigrationRefused("athenaeum.yaml is not a mapping")
    must_merge = "access" in doc or (adapters and "storage" in doc)
    if must_merge:
        # a key already present has to be merged, so the file is rewritten (comments are lost;
        # the previous text is kept in the migration record)
        if adapters:
            storage = doc.get("storage")
            storage = dict(storage) if isinstance(storage, dict) else {}
            merged = dict(storage.get("adapters") or {})
            merged.update(_plain(adapters))
            storage["adapters"] = merged
            doc["storage"] = storage
        doc["access"] = _plain(block)
        return yaml.safe_dump(doc, sort_keys=False)
    addition: dict[str, Any] = {}
    if adapters:
        addition["storage"] = {"adapters": _plain(adapters)}
    addition["access"] = _plain(block)
    head = text if not text or text.endswith("\n") else text + "\n"
    return head + ("\n" if head else "") + yaml.safe_dump(addition, sort_keys=False)


def apply_migration(
    plan: MigrationPlan,
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
    *,
    cache_dir: Path | None = None,
) -> ApplyResult:
    """Write the access block and the locations, move the pages, then check the layout.

    Refuses a plan whose read-set check failed. The config text it replaces is kept in
    the migration record. A failure part-way moves the pages back and restores the
    config before the error propagates.
    """
    if plan.nothing_to_do:
        raise MigrationRefused("there is nothing to migrate")
    if not plan.check.ok:
        raise MigrationRefused("the read-set check failed; a page would become readable")
    knowledge_root = store.directory()
    previous = local.read_config(knowledge_root)
    new_text = _merged_config_text(previous, plan.block, plan.adapters)
    record_id = (
        f"access-migrate-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    )
    area = local.area(RECORD_AREA, cache_dir=cache_dir)
    area.put(f"{record_id}.athenaeum.yaml.before", (previous or "").encode("utf-8"))
    snapshots: list[str] = []
    before_store = open_store(config, knowledge_root)
    if (sha := before_store.snapshot("athenaeum: snapshot before access migrate")) is not None:
        snapshots.append(sha)
    done: list[Move] = []
    live_store = before_store
    try:
        local.write_config(knowledge_root, new_text)
        new_config = load_config(knowledge_root)
        live_store = open_store(new_config, knowledge_root)
        for move in plan.moves:
            live_store.move(StoreKey(move.src, move.name), StoreKey(move.dst, move.name))
            done.append(move)
        _verify_applied(plan, new_config, store)
    except BaseException:
        # Put the config back first, then try every reverse move; a page that cannot be
        # moved back is named, never left behind a silent abort.
        failed: list[str] = []
        try:
            if previous is None:
                # The store's marker stays (athenaeum#3646): a store root without its
                # athenaeum.yaml would no longer refuse unbound writes under it.
                local.write_config(knowledge_root, local.STORE_MARKER_CONFIG)
            else:
                local.write_config(knowledge_root, previous)
        except Exception as exc:  # noqa: BLE001 - reported below, with the pages
            failed.append(f"athenaeum.yaml ({exc})")
        for move in reversed(done):
            try:
                live_store.move(StoreKey(move.dst, move.name), StoreKey(move.src, move.name))
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{move.key} ({exc})")
        if failed:
            raise MigrationRefused(
                "the migration failed and could not be fully rolled back; not restored: "
                + "; ".join(failed)
                + f". The previous config is kept as {record_id}.athenaeum.yaml.before"
            ) from None
        raise
    if (sha := live_store.snapshot("athenaeum: access migrate")) is not None:
        snapshots.append(sha)
    area.put(
        f"{record_id}.json",
        json.dumps(
            {
                "record_id": record_id,
                "moved": [m.key for m in plan.moves],
                "previous_config": f"{record_id}.athenaeum.yaml.before",
            },
            indent=2,
        ).encode("utf-8"),
    )
    return ApplyResult(
        record_id=record_id,
        moved=len(done),
        config_path="athenaeum.yaml",
        previous_config=f"{record_id}.athenaeum.yaml.before",
        snapshots=tuple(snapshots),
    )


def _verify_applied(
    plan: MigrationPlan, new_config: dict[str, Any] | None, store: storage.StorageFacade
) -> None:
    """Check what the apply actually produced, not what the plan said it would.

    The config file is read back from disk and its ``access:`` block compiled; every page
    now present is listed with the location it really sits on; and the read-set check is
    run with the pre-migration rule (the subjects the plan built from the pre-migration
    config) as the before set and the written policy over that layout as the after set.
    Raises :class:`MigrationRefused` when the block does not compile or any page widens.
    """
    knowledge_root = store.directory()
    text = local.read_config(knowledge_root)
    try:
        written = yaml.safe_load(text or "")
    except yaml.YAMLError as exc:
        raise MigrationRefused(f"the written athenaeum.yaml is not valid YAML: {exc}") from exc
    block = written.get("access") if isinstance(written, dict) else None
    if not isinstance(block, Mapping):
        raise MigrationRefused("the written athenaeum.yaml has no access: block")
    moved_from = {(m.dst, m.name): m.src for m in plan.moves}
    now = _gather_pages(new_config, store)
    before_pages: list[PageInfo] = []
    layout: dict[str, str] = {}
    for page in now:
        # a page the plan moved was on its source surface before; any other page, a late
        # arrival included, was where it is now
        origin = moved_from.get((page.surface, page.name), page.surface)
        before_pages.append(PageInfo(page.key, origin, page.name, page.meta))
        layout[page.key] = page.surface
    try:
        result = check_read_sets(block, before_pages, layout, plan.subjects)
    except MigrationRefused as exc:
        raise MigrationRefused(f"{exc}; the migration was rolled back") from exc
    if not result.ok:
        widened = sorted({k for row in result.rows for k in row.widened})
        raise MigrationRefused(
            "the read-set check failed on what the migration produced (would become readable: "
            + ", ".join(widened[:5])
            + "); the migration was rolled back"
        )
