# SPDX-License-Identifier: Apache-2.0
"""Source-handle registry builder (issue athenaeum#453, epic athenaeum#422).

The fact-mining pipeline (the source adapters) needs a canonical mapping
from a wiki entity to the corpus handles it resolves against — the domains,
email aliases, Slack channels/user-ids, LinkedIn URL, partner domains, Drive
folder ids and Mural board ids that identify the same real-world entity across
external sources. Those handles live ON the entity page as frontmatter (the
wiki owns knowledge about entities; adapters consume it), round-tripped
byte-for-byte by tier0 passthrough.

This module compiles that scattered frontmatter into a single ``registry.json``
index — ``entity uid → handle set`` — that adapters can load without walking
the wiki. It is a deterministic, LLM-free read of the wiki tree, exactly like
the ``people`` and ``compile-as-of`` commands.

**Tooling only — no data.** This builder ships in the public OSS repo and is
tested with synthetic fixtures. Populating real client handles is a separate,
operator-only, private-store operation (issue athenaeum#454); the builder must emit a
well-formed registry even when zero handles are populated, so athenaeum#454 is never a
precondition for it working.

Layering: L1 (data model — reads the wiki tree via :mod:`athenaeum.models`,
the L1 hub, for :func:`~athenaeum.models.parse_frontmatter`). No config, no
LLM client. Factoring rule: this module owns ONLY the deterministic
frontmatter → registry compile (extract known handle keys, sort, serialize);
it must never invent new handle keys' semantics or validate the handle
VALUES beyond non-empty-string cleanup — a source handle's meaning belongs to
the adapter that consumes it.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Collection
from pathlib import Path
from typing import Any, Iterable

from athenaeum import storage
from athenaeum.clock import now_epoch
from athenaeum.models import non_mapping_block_body, parse_frontmatter
from athenaeum.request_context import current_caller
from athenaeum.storage import AccessDenied, BackendKeyError, dir_view, local

log = logging.getLogger(__name__)

#: List-valued source-handle keys — each holds zero or more string handles.
LIST_HANDLE_KEYS: tuple[str, ...] = (
    "domains",
    "alt_emails",
    "slack_channels",
    "slack_user_ids",
    "partner_domains",
    "drive_folder_ids",
    "mural_board_ids",
)

#: Scalar source-handle keys — a single string value, empty when unset.
SCALAR_HANDLE_KEYS: tuple[str, ...] = (
    "linkedin_url",
    "handles_verified",
    "apollo_organization_id",
    # Issue athenaeum#902: Google People API resource name (`people/c123...`) for a
    # contact-sync record. Registered here — the same seeding path
    # `apollo_organization_id` (athenaeum#874) uses — so `collect_handles` picks it
    # up from frontmatter and contact-sync records resolve their target person
    # deterministically through registry.json instead of by reasoning. 89% of
    # resource names recur day over day, so the registry warms almost at once.
    #
    # Unlike `email` (see `corrections_registry.EMAIL_HANDLE_KEY`), a resource name is an
    # opaque provider id, not a contact identifier: it is not PII, so it belongs
    # in the registry rather than on the PII surface.
    "google_resource_name",
)

#: All source-handle keys, in canonical (template) order. This is the
#: contract documented in ``docs/extending/source-handles.md``; keep the three in
#: sync.
SOURCE_HANDLE_KEYS: tuple[str, ...] = LIST_HANDLE_KEYS + SCALAR_HANDLE_KEYS

#: Handle keys that do not by themselves say two pages are one record: a
#: verification date, and handles that other entities legitimately share.
_NON_IDENTITY_HANDLE_KEYS = frozenset(
    {
        "handles_verified",
        "partner_domains",
        "slack_channels",
        "slack_user_ids",
        "drive_folder_ids",
        "mural_board_ids",
    }
)


def identity_handle_keys(page_type: str | None) -> tuple[str, ...]:
    """The registered source-handle keys that identify one record of *page_type*.

    Registration is not per type (every key in :data:`SOURCE_HANDLE_KEYS` applies
    to any typed page), except that a ``person`` page's ``slack_user_ids`` are
    that person's own. An untyped page has none (athenaeum#4153).
    """
    if page_type is None:
        return ()
    own = {"slack_user_ids"} if page_type == "person" else set()
    return tuple(
        key for key in SOURCE_HANDLE_KEYS if key in own or key not in _NON_IDENTITY_HANDLE_KEYS
    )


#: registry.json schema version. Bump when the on-disk shape changes so
#: adapters can detect an incompatible index.
REGISTRY_VERSION = 1


def _clean_list(value: Any) -> list[str]:
    """Coerce a frontmatter list value into a list of non-empty strings.

    Tolerant of the shapes YAML frontmatter actually produces: a real list,
    a lone scalar (authored without brackets), or ``None``/missing. Falsy and
    whitespace-only entries are dropped so ``[""]`` or ``[null]`` count as
    unpopulated rather than smuggling empty handles into the index.
    """
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    out: list[str] = []
    for item in items:
        if item is None:
            continue
        text = str(item).strip()
        if text:
            out.append(text)
    return out


def _clean_scalar(value: Any) -> str:
    """Coerce a frontmatter scalar into a trimmed string ("" when unset)."""
    if value is None:
        return ""
    return str(value).strip()


def collect_handles(meta: dict[str, Any]) -> dict[str, Any]:
    """Extract the populated source-handle keys from one page's frontmatter.

    Returns a dict containing only the keys that carry a real value, in
    canonical :data:`SOURCE_HANDLE_KEYS` order — list keys as cleaned
    ``list[str]``, scalar keys as non-empty ``str``. An entity with no
    populated handles yields ``{}`` (its caller then omits it from the
    registry), which is what makes the zero-handles case well-formed.
    """
    handles: dict[str, Any] = {}
    for key in LIST_HANDLE_KEYS:
        cleaned_list = _clean_list(meta.get(key))
        if cleaned_list:
            handles[key] = cleaned_list
    for key in SCALAR_HANDLE_KEYS:
        cleaned_scalar = _clean_scalar(meta.get(key))
        if cleaned_scalar:
            handles[key] = cleaned_scalar
    return handles


class UnplaceableSourceHandleError(Exception):
    """A raw-intake file's populated source-handle key(s) could not be placed
    as frontmatter on any page written for it (issue athenaeum#1109).

    Silently letting a populated :data:`SOURCE_HANDLE_KEYS` value fall through
    into page-body prose is the exact defect this guards against: the page
    compiles, the intake reports success, and ``registry.json`` is left
    silently missing the handle. Raising here — instead of logging a warning
    and letting the write proceed — surfaces the loss the same way every
    other Tier-2/3 processing failure already is: the raw file is left on
    disk untouched (nothing from this call is written), the run's per-file
    failure/stuck-file ledger records it, and the file is retried next run.

    :func:`athenaeum.tier0_marks.tier0_handle_upsert` (and ``tier0_passthrough``)
    are the deterministic paths that ordinarily place a source handle as
    frontmatter without ever reaching here. This is the backstop for
    whatever those decline onto, or that never reaches tier0 at all.
    """


def assert_handles_placed(
    incoming: dict[str, Any], written_metas: Iterable[dict[str, Any]]
) -> None:
    """Raise :class:`UnplaceableSourceHandleError` if a source handle
    populated in *incoming* is missing from every dict in *written_metas*.

    *incoming* is normally :func:`collect_handles` applied to a raw file's
    OWN frontmatter; *written_metas* is the frontmatter of every page that
    raw's processing is about to write. A no-op when *incoming* is empty —
    the raw carries no source handles at all, the overwhelmingly common
    case — so this costs nothing on the hot path.

    List-valued keys compare as sets (placement, not list order, is the
    guarantee); scalar keys compare by value.
    """
    if not incoming:
        return
    placed: dict[str, Any] = {}
    for meta in written_metas:
        placed.update(collect_handles(meta))
    missing = [
        key
        for key, value in incoming.items()
        if (
            set(value) != set(placed.get(key) or [])
            if key in LIST_HANDLE_KEYS
            else placed.get(key) != value
        )
    ]
    if missing:
        raise UnplaceableSourceHandleError(
            f"source handle key(s) {sorted(missing)} were populated on the raw "
            "intake file but did not land as frontmatter on any page written "
            "for it — refusing to let them fall through to the LLM tiers and "
            "be folded into page-body prose instead (issue athenaeum#1109)"
        )


def _top_level_pages(
    store: storage.StorageFacade, refused: list[str] | None = None
) -> list[tuple[str, str]]:
    """``(file name, text)`` of each readable top-level ``*.md`` page, sorted by name.

    A leading-underscore file is not a page and is left out; an unreadable or
    non-UTF-8 file is skipped. A missing wiki directory yields nothing. The name of a
    page skipped because reading it was refused goes into *refused*.
    """
    files = dir_view(store.directory("wiki")).files
    found: list[tuple[str, str]] = []
    for listed in files.list(recursive=False, pattern="*.md"):
        name = listed.key.name
        if name.startswith("_"):
            continue
        try:
            raw = files.read(name)
            if raw is None:
                continue
            found.append((name, raw.decode("utf-8")))
        except (AccessDenied, local.LocalRefusal, BackendKeyError):
            if refused is not None:
                refused.append(name)
        except (OSError, UnicodeDecodeError):
            continue
    return found


def _page_front_matter(text: str) -> tuple[dict[str, Any] | None, str]:
    """``(front matter, body)`` of a page; ``None`` front matter when it cannot be used.

    A page whose block is a list or a bare value, or that the parser cannot build (an
    impossible date, nesting too deep), is one page to skip, never a failed build.
    """
    try:
        rest = non_mapping_block_body(text)
        if rest is not None:
            return None, rest
        return parse_frontmatter(text)
    except Exception:  # noqa: BLE001 - one page's text, whatever it raises
        return None, ""


def _warn_unusable(count: int) -> None:
    if count:
        log.warning("%d page(s) left out of the index: unusable front matter", count)


def build_registry(
    store: storage.StorageFacade, *, uids_read: set[str] | None = None
) -> dict[str, Any]:
    """Compile the source-handle registry from a wiki tree.

    Walks the wiki's ``*.md`` pages (skipping ``_``-prefixed non-entity pages),
    parses each page's frontmatter, and records every entity that carries at
    least one populated source handle as ``entities[uid]``. Type-agnostic: any
    page with a non-empty ``uid`` and a populated handle is indexed (the keys
    live on the person/company templates, but nothing stops another entity
    type from carrying them).

    The returned dict is deterministic — entities are sorted by uid and each
    handle set preserves canonical key order — so re-running on an unchanged
    wiki produces byte-identical output. When no entity has any populated
    handle (the degenerate seed-not-landed-yet case, issue athenaeum#453/#454), the
    result is still well-formed: ``entities`` is an empty object and
    ``entity_count`` is ``0``.

    *uids_read*, when given, gets the uid of every page read, those without a
    handle too, which ``entities`` leaves out.
    """
    entities: dict[str, dict[str, Any]] = {}
    unusable = 0
    for _name, text in _top_level_pages(store):
        meta, _ = _page_front_matter(text)
        unusable += meta is None
        if not meta:
            continue
        uid = _clean_scalar(meta.get("uid"))
        if not uid:
            continue
        if uids_read is not None:
            uids_read.add(uid)
        handles = collect_handles(meta)
        if not handles:
            continue
        entities[uid] = {
            "type": _clean_scalar(meta.get("type")),
            "name": _clean_scalar(meta.get("name")),
            "handles": handles,
        }

    _warn_unusable(unusable)
    ordered = {uid: entities[uid] for uid in sorted(entities)}
    return {
        "version": REGISTRY_VERSION,
        "entity_count": len(ordered),
        "entities": ordered,
    }


def render_registry(registry: dict[str, Any]) -> str:
    """Serialize a registry dict to canonical JSON text (trailing newline)."""
    return json.dumps(registry, indent=2, sort_keys=False, ensure_ascii=False) + "\n"


#: Relpath of the ``body_email_index`` kind of :mod:`athenaeum.storage.local`: the
#: body-address sidecar ``athenaeum registry`` builds in the same pass as
#: ``registry.json`` (athenaeum#2714). It is a private cache file, recomputed on each
#: machine, and is never written at the knowledge root (athenaeum#3477).
BODY_EMAIL_INDEX_NAME = "registry-body-emails.json"


def _body_emails(body: str) -> list[str]:
    """Every address in *body*, in order.

    Asks the sensitivity registry (:func:`athenaeum.sensitivity.email_matches`)
    rather than keeping a pattern here, so this index and
    :mod:`athenaeum.identity_resolution` agree on what an address is
    (athenaeum#3525).
    """
    from athenaeum.sensitivity import email_matches

    return [m.value for m in email_matches(body)]


def body_email_key(address: str) -> str:
    """Sidecar key for *address*: sha256 of its casefolded, stripped form.

    Keyed by digest so the sidecar never stores a raw address — a query hashes
    its own address and does an O(1) lookup.
    """
    return hashlib.sha256(address.strip().lower().encode("utf-8")).hexdigest()


def _is_person_page(meta: dict[str, Any] | None) -> bool:
    """True when *meta* declares ``type: person``.

    Only person pages own an address for the body fallback (athenaeum#2714):
    a company, project or meeting page that MENTIONS someone's address in its
    body must not resolve that address to itself.
    """
    return bool(meta) and _clean_scalar(meta.get("type") if meta else "") == "person"


def build_body_email_index(
    store: storage.StorageFacade,
    refused: list[str] | None = None,
    read: list[str] | None = None,
) -> dict[str, Any]:
    """Compile ``address digest -> [[uid, filename], ...]`` from page BODIES.

    One pass over the wiki's ``*.md`` pages at build time (athenaeum#2714), so a
    recall query never scans page bodies. Only pages with a non-empty ``uid``
    are indexed; frontmatter addresses are not (they belong to the registry
    handle set / excluded store). Only ``type: person`` pages are indexed, so
    an address a non-person page merely mentions never resolves to that page.
    Deterministic: sorted keys and entries. A page refused to this caller is left out
    and named in *refused*: an index built that way is not complete.
    """
    index: dict[str, set[tuple[str, str]]] = {}
    unusable = 0
    for name, text in _top_level_pages(store, refused):
        if read is not None:
            read.append(name)
        meta, body = _page_front_matter(text)
        unusable += meta is None
        uid = _clean_scalar(meta.get("uid")) if meta else ""
        if not uid or not _is_person_page(meta):
            continue
        for address in _body_emails(body):
            index.setdefault(body_email_key(address), set()).add((uid, name))
    _warn_unusable(unusable)
    return {
        "version": REGISTRY_VERSION,
        "addresses": {k: [list(e) for e in sorted(index[k])] for k in sorted(index)},
    }


def body_email_index_state(wiki: Path) -> local.State:
    """The body-address index file of the knowledge root whose wiki is *wiki* (athenaeum#4046)."""
    resolved = local.probe(wiki).resolved
    key = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
    return local.state("body_email_index", key=key)


def _page_name(entry: object) -> str | None:
    """The file name of a well-formed ``[uid, file name]`` index entry, else ``None``."""
    if isinstance(entry, list) and len(entry) == 2 and isinstance(entry[1], str):
        return entry[1]
    return None


def prune_body_email_index(wiki: Path, removed: Collection[str] | None = None) -> int | None:
    """Take removed pages out of *wiki*'s body-address index (athenaeum#4241).

    A caller that knows which page files it removed or renamed names them in
    *removed*, and only their entries go: a folder that is half there for now costs
    nothing. With ``None`` (``registry``, a record-only retire) the wiki folder is
    listed once and an entry whose name it does not show goes. A folder that is
    missing, cannot be listed or shows no page may only be briefly away (an empty
    mount point), so then nothing goes: an emptied index would count as complete. A
    malformed entry goes either way. A damaged file is emptied, and the next tick or
    lookup rebuilds it. The unkeyed file of an older version is emptied: nothing
    reads its entries. A failure is logged, never raised. Returns how many addresses
    the root's index still holds, ``None`` when it has no usable file.
    """
    remaining = None
    try:
        state = body_email_index_state(wiki)
        if local.probe(state.path).is_file:
            addresses = _stored_addresses(state)[1]
            if addresses is None:
                # emptied, and still damaged enough for the next tick to rebuild
                state.put({"version": REGISTRY_VERSION}, expect=local.ANY)
                body_email_retry_state(wiki).delete()
            else:
                listed = local.page_names(wiki) if removed is None else None
                if removed is None and not listed:
                    log.warning(
                        "body-address index: the wiki folder shows no page, so no "
                        "entry is dropped"
                    )
                gone = set(removed or ())
                kept = {
                    key: live
                    for key, entries in addresses.items()
                    if isinstance(entries, list)
                    and (
                        live := [
                            e
                            for e in entries
                            if (name := _page_name(e)) is not None
                            and name not in gone
                            and (not listed or name in listed)
                        ]
                    )
                }
                if kept != addresses:
                    built = {"version": REGISTRY_VERSION, "addresses": kept}
                    state.put(built, expect=local.ANY)
                remaining = len(kept)
    except Exception as exc:  # noqa: BLE001 - never stop a removal half way
        _log_unpruned(exc)
    try:
        unkeyed = local.state("body_email_index_unkeyed")
        if local.probe(unkeyed.path).is_file:
            unkeyed.put({"version": REGISTRY_VERSION, "addresses": {}}, expect=local.ANY)
    except Exception as exc:  # noqa: BLE001 - never stop a removal half way
        _log_unpruned(exc)
    return remaining


def _log_unpruned(exc: Exception) -> None:
    log.error(
        "body-address index may still name a removed page (%s); run `athenaeum registry`",
        type(exc).__name__,
    )


_SAVES_BODY_EMAIL_INDEX = ("cli", "hook", "librarian", "scheduled")


#: How long a tick waits before it builds again an index that could not be saved.
_RETRY_AFTER_SECONDS = 86400


def _stored_addresses(state: local.State) -> tuple[bool, dict[str, Any] | None]:
    """``(present, addresses)``: *addresses* is ``None`` when the file is damaged."""
    try:
        stored = state.get()
    except (ValueError, OSError, RecursionError):
        return True, None
    if stored is None:
        return False, None
    value = stored.value
    addresses = value.get("addresses") if isinstance(value, dict) else None
    return True, addresses if isinstance(addresses, dict) else None


def body_email_retry_state(wiki: Path) -> local.State:
    """When a tick last failed to save *wiki*'s body-address index."""
    key = hashlib.sha256(str(local.probe(wiki).resolved).encode("utf-8")).hexdigest()[:16]
    return local.state("body_email_index_retry", key=key)


def body_email_index_needs_build(wiki: Path) -> bool:
    """Whether an upgraded machine still lacks a usable index file for *wiki*, and no
    build failed to be saved within the last day. Opens no store."""
    present, addresses = _stored_addresses(body_email_index_state(wiki))
    if addresses is not None:
        return False
    if not present and not local.probe(local.state("body_email_index_unkeyed").path).is_file:
        return False
    if not local.page_names(wiki):
        return False  # nothing to build from yet, and no reason to wait a day
    retry = body_email_retry_state(wiki)
    if not local.probe(retry.path).is_file:
        return True
    try:
        failed = retry.get()
        at = float(failed.value["at"]) if failed is not None else 0.0
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return True
    # a time ahead of the clock, or no time at all, holds nothing back
    return not 0 <= now_epoch() - at < _RETRY_AFTER_SECONDS


def upgrade_body_email_index(store: storage.StorageFacade, wiki: Path) -> None:
    """Build this root's body-address index where only the unkeyed one exists
    (athenaeum#4046), so a long-running server does not rebuild it on every lookup.

    A tick calls this: it never raises. What goes wrong is one warning, and the
    build is not tried again for a day.
    """
    try:
        if not body_email_index_needs_build(wiki):
            return
        # recorded first, so a build that fails part way also waits a day
        body_email_retry_state(wiki).put({"at": now_epoch()}, expect=local.ANY)
        # A lookup of an address nobody has: it builds and saves the index if it may.
        lookup_body_email(store, "nobody@example.invalid")
        if _stored_addresses(body_email_index_state(wiki))[1] is not None:
            body_email_retry_state(wiki).delete()
    except Exception as exc:  # noqa: BLE001 - never stop or fail a tick
        log.warning("body-address index was not built: %s", type(exc).__name__)


def _load_body_email_addresses(store: storage.StorageFacade, wiki: Path) -> object:
    """The ``addresses`` map for this root, or ``None`` when no index was ever built.

    A machine that upgraded has only the unkeyed file, which may hold another root's
    pages, so it is never read: the index is built from this store instead. So is a
    damaged file of this root.
    """
    state = body_email_index_state(wiki)
    present, addresses = _stored_addresses(state)
    if addresses is not None:
        return addresses
    if not present and not local.probe(local.state("body_email_index_unkeyed").path).is_file:
        return None
    refused: list[str] = []
    read: list[str] = []
    built = build_body_email_index(store, refused, read)
    # Saved only when the whole wiki was read: by the owner's own command line or
    # hook, or a scheduled or librarian run, with nothing refused. A narrower view
    # would be kept as the index for everyone.
    caller = current_caller()
    if not read:  # missing or empty for now: an empty index would count as complete
        log.warning("body-address index not saved: no page could be read")
    elif refused:
        log.warning("body-address index not saved: %d page(s) were refused", len(refused))
    elif caller is not None and caller.system_name in _SAVES_BODY_EMAIL_INDEX:
        try:
            state.put(built, expect=local.ANY)
        except (OSError, local.LocalRefusal):
            log.warning("body-address index could not be saved; rebuilt for this call only")
    return built["addresses"]


def lookup_body_email(
    store: storage.StorageFacade,
    address: str,
    *,
    sidecar_cache: dict[str, Any] | None = None,
) -> list[str]:
    """Sorted uids of pages whose body carried *address* at the last build.

    O(1) after one JSON load of the sidecar. Each hit is re-verified against
    its page (one file read per candidate, never a corpus scan), so a page
    edited since the build cannot resolve on an address it no longer carries.
    The sidecar is the private ``body_email_index`` cache kind, one file per knowledge
    root. Missing/unreadable/malformed sidecar (a machine that never ran ``athenaeum
    registry``) returns ``[]``: the caller reports plain ``no-match``.

    *sidecar_cache* (issue athenaeum#3786): a dict the caller keeps for one
    read-only window, so many lookups load the sidecar once. The first call
    stores what it loaded (or that nothing loaded) there; later calls reuse
    it. ``None`` loads the sidecar on every call.
    """
    wiki_path = store.directory("wiki")
    if sidecar_cache is not None and "addresses" in sidecar_cache:
        addresses = sidecar_cache["addresses"]
    else:
        try:
            addresses = _load_body_email_addresses(store, wiki_path)
        except (AccessDenied, local.LocalRefusal, BackendKeyError):
            raise
        except (OSError, ValueError):
            if sidecar_cache is not None:
                sidecar_cache["addresses"] = None
            return []
        if sidecar_cache is not None:
            sidecar_cache["addresses"] = addresses
    entries = addresses.get(body_email_key(address)) if isinstance(addresses, dict) else None
    if not isinstance(entries, list):
        return []
    wanted = address.strip().lower()
    uids: set[str] = set()
    for entry in entries:
        if not (isinstance(entry, list) and len(entry) == 2):
            continue
        uid, filename = entry
        if not (isinstance(uid, str) and isinstance(filename, str)) or "/" in filename:
            continue
        try:
            raw_page = dir_view(wiki_path).files.read(filename)
            if raw_page is None:
                continue
            text = raw_page.decode("utf-8")
        except (OSError, UnicodeDecodeError, BackendKeyError, local.LocalRefusal):
            continue
        meta, body = _page_front_matter(text)
        if _clean_scalar(meta.get("uid") if meta else "") != uid or not _is_person_page(meta):
            continue
        if any(a.lower() == wanted for a in _body_emails(body)):
            uids.add(uid)
    return sorted(uids)
