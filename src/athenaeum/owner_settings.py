# SPDX-License-Identifier: Apache-2.0
"""Settings for the workspace owner (tier 1).

The resolvers for ``owner.*`` and the writer of the ``owner:`` block, moved
out of :mod:`athenaeum.config` (athenaeum#3337). Behaviour is unchanged: same
keys, same defaults, same errors. :mod:`athenaeum.config` imports every name
here back, so ``from athenaeum.config import resolve_owner`` keeps working.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

from typing import Any


def resolve_owner(config: dict[str, Any] | None) -> dict[str, Any] | None:
    """Resolve the workspace owner identity from config (issue athenaeum#263).

    The owner is the single canonical person the knowledge base belongs to.
    Athenaeum ships to PyPI, so the owner identity must NEVER be hardcoded in
    source — it comes entirely from ``athenaeum.yaml``::

        owner:
          uid: <owner-person-uid>                # canonical owner person UID
          google_contact: people/<contact-id>    # owner Google contact id
          aliases: ["<your_user_handle>", ...]   # optional name/handle aliases
          emails: ["<you@example.com>", ...]     # optional owner addresses

    Aliases used for name matching must be FULL names (≥2 tokens); a
    single-token alias is ignored for name matching so it cannot absorb
    every stranger who shares that one name.

    ``emails`` lists the owner's OWN mailbox addresses. It is not a match
    signal — nothing binds a page to the owner because it shares an address.
    It is an EXCLUSION list: the person merge refuses to union one of these
    onto a page that is not the owner's, so a contaminated import fragment
    cannot silently attribute the operator's mailbox to an unrelated contact
    (issue athenaeum#1739). Addresses are lowercased and blanks dropped.

    Returns a normalized dict ``{"uid", "google_contact", "aliases", "emails"}``
    when at least one usable field is set, else ``None``. A ``None`` return
    makes every owner-aware behavior (auto-bind, owner join keys, ``user_*``
    routing, the merge address guard) inert so the package works for any user
    with no owner configured. No default is seeded into ``_DEFAULTS`` (issue
    athenaeum#231) — an unset owner is genuinely empty.
    """
    if not isinstance(config, dict):
        return None
    raw = config.get("owner")
    if not isinstance(raw, dict):
        return None

    def _clean_str(value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()

    uid = _clean_str(raw.get("uid"))
    google_contact = _clean_str(raw.get("google_contact"))
    aliases_raw = raw.get("aliases")
    aliases: list[str] = []
    if isinstance(aliases_raw, list):
        aliases = [s for s in (_clean_str(a) for a in aliases_raw) if s]
    emails_raw = raw.get("emails")
    emails: list[str] = []
    if isinstance(emails_raw, list):
        emails = [s.lower() for s in (_clean_str(e) for e in emails_raw) if s]

    if not (uid or google_contact or aliases or emails):
        return None  # blank/empty owner block is inert
    return {
        "uid": uid,
        "google_contact": google_contact,
        "aliases": aliases,
        "emails": emails,
    }


def resolve_owner_asserter(config: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the owner's OIDC ``asserter`` identity block, or ``None`` (athenaeum#328).

    Read from ``owner.asserter`` in ``athenaeum.yaml``. Used by
    ``repair --backfill-sources`` to stamp ``on_behalf_of`` on a
    ``user-stated`` upgrade WHEN a durable identity is configured. Transcripts
    carry no OIDC identity, so an unset block leaves ``on_behalf_of`` absent
    (the athenaeum#327 fallback). Returns the raw dict unchanged for
    :func:`athenaeum.models.asserter_identity_key` to key on; a non-dict or
    empty block is inert.
    """
    if not isinstance(config, dict):
        return None
    owner = config.get("owner")
    if not isinstance(owner, dict):
        return None
    asserter = owner.get("asserter")
    if isinstance(asserter, dict) and asserter:
        return asserter
    return None


#: ``memory_type`` values an auto-memory file can carry (the filename prefix or
#: its own ``metadata.type``); the allowed members of the owner bridge list.
OWNER_BRIDGE_MEMORY_TYPES: frozenset[str] = frozenset(
    {"feedback", "project", "reference", "user", "recall"}
)


def resolve_owner_bridge_memory_types(config: dict[str, Any] | None) -> list[str]:
    """Return the auto-memory ``memory_type`` values bridged to the owner page (athenaeum#2690).

    Read from ``owner.bridge_memory_types`` in ``athenaeum.yaml``. A first-person
    auto-memory note otherwise compiles only into ``wiki/auto-*.md``; every
    note whose author-set ``memory_type`` is in this list is also handed to the
    entity tier once per content, where the owner candidate classify and the
    owner-verify merge file it on the owner page. It does nothing unless an
    owner is configured (``owner.uid``) and that page resolves.

    Default ``["user"]``: ``user`` is the type an author gives a note about the
    person themselves. ``feedback`` is excluded on purpose, since those notes
    are mostly standing instructions to the assistant and would flood the
    owner's Preferences section with operating rules. An explicitly empty list
    disables the bridge. Unknown type names are ignored; an absent key, or a
    value that is not a list, falls back to the default.
    """
    default = ["user"]
    if not isinstance(config, dict):
        return default
    owner = config.get("owner")
    if not isinstance(owner, dict) or "bridge_memory_types" not in owner:
        return default
    raw = owner.get("bridge_memory_types")
    if not isinstance(raw, list):
        return default
    out: list[str] = []
    for item in raw:
        name = str(item).strip().lower() if item is not None else ""
        if name in OWNER_BRIDGE_MEMORY_TYPES and name not in out:
            out.append(name)
    return out


def owner_addresses(owner: dict[str, Any] | None) -> set[str]:
    """Return the owner's own mailbox addresses, lowercased (issue athenaeum#1739).

    Drawn from two places, both already operator-supplied config, exactly as
    :func:`athenaeum.dedupe._owner_addresses` computed them before issue
    athenaeum#2210 lifted this helper down here — ``pii`` (L3) must not import
    the L4 ``dedupe`` module, so this is the one definition both
    :mod:`athenaeum.dedupe` (the merge address guard) and
    :mod:`athenaeum.pii_attribution` (the D1-narrow operator-address check)
    now share:

    - ``owner["emails"]`` — the explicit owner-address list (see
      :func:`resolve_owner`).
    - Any configured alias that looks like an address (contains ``@``). The
      alias list already mixes display names with handles and git-author
      emails, so an owner who listed their address there gets the guard
      without having to restate it.

    *owner* is the already-RESOLVED owner dict (:func:`resolve_owner`'s
    return value), not the raw config. Empty when *owner* is falsy, which
    makes every caller inert when no owner is configured.
    """
    if not owner:
        return set()
    out: set[str] = set()
    for raw in owner.get("emails") or []:
        s = str(raw).strip().lower()
        if s:
            out.add(s)
    for alias in owner.get("aliases") or []:
        s = str(alias).strip().lower()
        if s and "@" in s:
            out.add(s)
    return out

