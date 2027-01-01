# SPDX-License-Identifier: Apache-2.0
"""Settings for storage, sensitivity, erasure and screening (tier 1).

The resolvers for the storage adapters, routes, mapping, history, git hooks,
intake roots and PII-scan exclusions (``storage.*``), the sensitivity classes
and routing (``sensitivity.*``), the PII hazard classifier
(``pii.hazard_classifier.*``), the off-corpus store (``off_corpus.*``), the
retention packs, redaction ledger and erasure key source (``erasure.*``), and
intake screening (``screening.*`` and ``librarian.hold_unscreened_raw``),
moved out of :mod:`athenaeum.config` (athenaeum#3342). Behaviour is unchanged:
same keys, same defaults, same errors. Import these names from here (athenaeum#3344).

:data:`_ACCESS_RANK`, :data:`VALID_MEDICAL_ACTIONS` and
:class:`ScreeningConfigError` moved here from :mod:`athenaeum.screening`, which
imports them back, so :func:`resolve_screening` no longer imports
:mod:`athenaeum.screening` inside its body.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, NamedTuple

from athenaeum.config_core import (
    StorageConfigError,
    logger,
)
from athenaeum.env_flags import env_bool
from athenaeum.storage import local

# Access levels ordered least → most restrictive (issue athenaeum#312). Only ``open``
# is world-readable; ``internal``/``confidential``/``personal`` are all
# owner-only for a restricted caller, so the ordering is used purely to
# guarantee the screener never *downgrades* an already-restrictive label.
# A literal, moved verbatim from :mod:`athenaeum.screening` (athenaeum#3342);
# ``tests/test_access_levels_single_definition.py`` binds this dict to
# ``models.ACCESS_LEVELS`` (athenaeum#3159).
_ACCESS_RANK: dict[str, int] = {
    "open": 0,
    "internal": 1,
    "confidential": 2,
    "personal": 3,
}

VALID_MEDICAL_ACTIONS = ("off", "label_restrict", "drop")


class ScreeningConfigError(ValueError):
    """Raised when the ``screening:`` config block is invalid or unsupported."""


def resolve_hold_unscreened_raw(config: dict[str, Any] | None) -> bool:
    """Resolve ``librarian.hold_unscreened_raw`` (athenaeum#3178).

    A boolean, default ``True``; read beside ``librarian.push_after_run``. A value
    that is not a boolean is a configuration error and fails the run.

    **When it takes effect.** Only when at least one routing or discard rule is
    configured (``sensitivity.routing.enabled`` is on, or any ``storage.routes``
    rule exists). With no rule nothing is held, whatever the value, and every
    commit is exactly what it was. The hold is off only when the key is set to
    ``false`` explicitly. A note stricter than
    ``privacy.labels.unlabelled`` is held whatever this value is.

    **What it does.** The compile run starts with a screening phase, before its
    first commit (the snapshot taken before a sync included). For every raw file
    not yet screened it applies value routing, discard and declared-field rules,
    writes any vault record first, replaces the raw file atomically with the
    screened text, then marks it screened. Screening a screened file changes
    nothing. With the hold on, no commit athenaeum makes includes a raw file that
    is neither screened nor processed: the whole-directory snapshots skip it, and
    the retirement snapshot commits the screened text. A file that cannot be
    screened without being processed (no declared page type on an installation
    that routes or discards a whole page type) is held until it has been
    processed; held files are counted in the run summary (``held=`` in the ``raw-screen`` segment).
    A file whose screening failed, including a failed vault write, stays
    unscreened and uncommitted and is reported. With the hold off the screening
    phase still runs first, but the snapshots stage raw files as before,
    including one that could not be screened, and the run summary names each
    (``unscreened_staged=``).

    **Messages.** With the hold on and a rule configured, a notice is printed when
    the rule is first loaded and by ``athenaeum storage status``: "Raw notes are
    not snapshotted before they are processed. Routed or discarded values are
    screened out of history and kept only in their vault, or nowhere for a
    discard." With the hold off and a rule configured, and raw intake kept in a git
    working tree, a warning is printed at the same two places: "librarian.hold_unscreened_raw
    is off and raw intake is kept in a git working tree: routed or discarded values
    can leak into that history." In either case, whenever raw intake is inside a git
    working tree or the knowledge directory is not a git repository, the output also
    says: "Anything else that commits or copies the knowledge directory can capture a
    raw file before it is screened, and a value already committed stays in history."
    ``athenaeum doctor`` lists raw files that are already committed and hold a routed
    or discarded value, by path and class only. It also warns about committed raw files
    git could not read, and raw folders git could not list: those are not known to be
    clean. A link in ``raw/`` is followed as it was committed, whatever the disk has now.

    **Outside the guarantee.** Raw intake addressed to a shared store
    (``raw/_stores/``) and answer files (``raw/answers/``) are not held: they are
    records other installs wait for. Sources named in
    ``librarian.non_intake_sources`` are a tool's operational files, not intake,
    and are not screened or held. Another program, or a sync client, that copies
    the directory can capture a raw file before it is screened; a value already
    committed stays in history (history is not rewritten). With
    ``storage.history: none`` the phase still rewrites raw files, since a synced
    folder has no commit to wait for: the file was readable, and may have been
    copied by a sync client, between being written and being screened. Text that no
    recogniser and no declared field identifies is not screened.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict) and "hold_unscreened_raw" in cfg:
            raw = cfg.get("hold_unscreened_raw")
            if not isinstance(raw, bool):
                raise StorageConfigError(
                    f"librarian.hold_unscreened_raw must be true or false, got {raw!r}"
                )
            return raw
    return True


def resolve_screening(config: dict[str, Any] | None) -> dict[str, dict[str, str]]:
    """Resolve intake-screening settings for ``remember()`` (issue athenaeum#320).

    Returns ``{"medical": {"action", "access"}}``. This first slice screens
    only the ``medical`` category; the action is one of ``off`` (default) /
    ``label_restrict``. Precedence per the module convention (env > yaml >
    default, no seed in ``_DEFAULTS`` so the code default stays reachable):
    ``ATHENAEUM_SCREEN_MEDICAL`` env > ``screening.medical.action`` yaml >
    ``off``.

    Raises :class:`athenaeum.screening.ScreeningConfigError` on an invalid or
    unsupported setting (unknown action, ``drop`` on medical, or a bad access
    level) so a mis-configured operator gets a clear signal at serve time
    rather than a silent no-op. ``label_restrict`` is inert until content
    actually matches, so an ``off``/unset install never touches intake.
    """
    action = "off"
    access = "personal"
    if isinstance(config, dict):
        screening = config.get("screening")
        if isinstance(screening, dict):
            medical = screening.get("medical")
            if isinstance(medical, dict):
                raw_action = medical.get("action")
                if isinstance(raw_action, str) and raw_action.strip():
                    action = raw_action.strip().lower()
                raw_access = medical.get("access")
                if isinstance(raw_access, str) and raw_access.strip():
                    access = raw_access.strip().lower()

    env = os.environ.get("ATHENAEUM_SCREEN_MEDICAL")
    if env is not None and env.strip():
        action = env.strip().lower()

    if action not in VALID_MEDICAL_ACTIONS:
        raise ScreeningConfigError(
            f"screening.medical.action={action!r} is invalid; expected one of "
            f"{VALID_MEDICAL_ACTIONS}."
        )
    if action == "drop":
        raise ScreeningConfigError(
            "screening.medical.action='drop' is not supported (medical is "
            "label-first); use label_restrict or off."
        )
    if access not in _ACCESS_RANK:
        raise ScreeningConfigError(
            f"screening.medical.access={access!r} is not a valid access level; "
            f"expected one of {tuple(_ACCESS_RANK)}."
        )

    return {"medical": {"action": action, "access": access}}


#: The values ``storage.history`` (and a per-adapter ``history``) may take.
# Ordered none-first on purpose: a ("git", ...) tuple literal reads as a git argv to
# the storage boundary lint (tests/storage_wave/test_storage_boundary.py).
HISTORY_VALUES = ("none", "git")


def resolve_storage_history(config: dict[str, Any] | None) -> str:
    """Resolve ``storage.history``: whether the knowledge directory keeps history (athenaeum#3160).

    ``git`` (the default) means the installation keeps its history in a git
    repository: ``athenaeum init`` creates one, ``snapshot`` commits to it, and
    a destructive operation relies on it as the restore point. ``none`` declares
    plain files: ``athenaeum init --no-history`` writes it and creates no
    repository, and ``snapshot`` returns ``None`` without running git. Under
    ``none`` there is no history-based restore point or command: a removal or
    replacement is recoverable only from the shared undo area, within the undo window
    (``librarian.undo_window_days``), and through the storage medium after it.
    Any other value raises :class:`StorageConfigError`. A single location can
    override this with ``storage.adapters.<name>.history``; unset, it follows
    the installation. Not seeded in ``_DEFAULTS`` (issue athenaeum#187).
    """
    if not isinstance(config, dict):
        return "git"
    storage_cfg = config.get("storage")
    if not isinstance(storage_cfg, dict) or "history" not in storage_cfg:
        return "git"
    raw = storage_cfg.get("history")
    if not isinstance(raw, str) or raw.strip() not in HISTORY_VALUES:
        raise StorageConfigError(f"storage.history must be 'git' or 'none', got {raw!r}")
    return raw.strip()


def resolve_storage_config_with_adapter(
    config: dict[str, Any] | None = None,
    held: dict[str, Any] | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    """*config*, with surface *name* declared as *held* declares it when *config* does not.

    Reads ``storage.adapters``. A compile into a surface whose own configuration does
    not name it takes the surface's declaration from the open store; a declaration
    *config* does make, ``read_only`` included, is kept.
    """
    declared = (((held or {}).get("storage") or {}).get("adapters") or {}).get(name)
    config = config or {}
    block = config.get("storage") or {}
    adapters = block.get("adapters") or {}
    if declared is None or name in adapters:
        return config
    return {**config, "storage": {**block, "adapters": {**adapters, name: declared}}}


def resolve_storage_git_hooks_and_signing(config: dict[str, Any] | None) -> bool:
    """Resolve ``storage.git.hooks_and_signing``: whether athenaeum's git uses hooks and signing.

    ``False`` (the default, operator ruling 2026-11-29) means every git command
    the storage seam starts runs with ``core.hooksPath`` pointed at an empty
    directory and ``commit.gpgsign`` / ``tag.gpgsign`` off, so athenaeum's own
    commits never run a hook or wait for a signing key. ``True`` leaves the
    operator's own git configuration in force. The environment variable
    ``ATHENAEUM_GIT_HOOKS_AND_SIGNING`` overrides it at run time. Anything but a
    YAML boolean raises :class:`StorageConfigError`. What is affected, why it is
    off by default, and what happens to a remote that requires signed commits: see
    [Git hooks and commit signing](../guides/git-hooks-and-signing.md). Not seeded
    in ``_DEFAULTS`` (issue athenaeum#187).
    """
    if not isinstance(config, dict):
        return False
    storage_cfg = config.get("storage")
    if not isinstance(storage_cfg, dict):
        return False
    git_cfg = storage_cfg.get("git")
    if not isinstance(git_cfg, dict) or "hooks_and_signing" not in git_cfg:
        return False
    raw = git_cfg.get("hooks_and_signing")
    if not isinstance(raw, bool):
        raise StorageConfigError(
            f"storage.git.hooks_and_signing must be true or false, got {raw!r}"
        )
    return raw


def resolve_storage_intake_roots(
    config: dict[str, Any] | None,
) -> list[tuple[str, str]] | None:
    """Resolve ``storage.intake_roots``: the outside folders ``raw/`` may link to (athenaeum#3506).

    Each entry names one symlink under ``raw/`` and the directory it leads to::

        storage:
          intake_roots:
            - link: raw/auto-memory/my-project
              target: /path/to/that/project/memory

    ``link`` is relative to the knowledge directory and starts with ``raw/``;
    ``target`` is an absolute path (``~`` is expanded). The store reads through a
    symlink at exactly that place, and only while it leads to exactly that
    directory, compared by device and inode; it never writes, moves or deletes
    through it, except that the retire pass may delete a file it has compiled, through
    the folder's own location at its real path. Every other symlinked directory is
    refused. Each absolute ``recall.extra_intake_roots`` entry is declared the same
    way by its entry, and is not listed here.

    Returns ``(link, target)`` pairs, or ``None`` when the key is absent. Absent
    means the installation has never recorded its linked folders: the first
    ``athenaeum run`` does that once
    (:func:`athenaeum.storage.intake_roots.write_storage_intake_roots`), and
    until then nothing outside is trusted. A present key, even an empty list,
    is the whole list. A malformed entry raises :class:`StorageConfigError`.
    Not seeded in ``_DEFAULTS`` (issue athenaeum#187).
    """
    if not isinstance(config, dict):
        return None
    storage_cfg = config.get("storage")
    if not isinstance(storage_cfg, dict) or "intake_roots" not in storage_cfg:
        return None
    raw = storage_cfg.get("intake_roots")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StorageConfigError("storage.intake_roots must be a list of {link, target} entries")
    out: list[tuple[str, str]] = []
    for item in raw:
        link = item.get("link") if isinstance(item, dict) else None
        target = item.get("target") if isinstance(item, dict) else None
        if not isinstance(link, str) or not isinstance(target, str):
            raise StorageConfigError(
                f"storage.intake_roots: each entry needs a 'link' and a 'target', got {item!r}"
            )
        parts = link.split("/")  # names are kept exactly as written
        if parts[0] != "raw" or len(parts) < 2 or any(p in ("", ".", "..") for p in parts):
            raise StorageConfigError(
                f"storage.intake_roots: link {link!r} must be a path under raw/, "
                "relative to the knowledge directory"
            )
        expanded = os.path.expanduser(target.strip())
        if not os.path.isabs(expanded):
            raise StorageConfigError(
                f"storage.intake_roots: target {target!r} must be an absolute path"
            )
        out.append(("/".join(parts), os.path.normpath(expanded)))
    return out



def resolve_storage_mapping(config: dict[str, Any] | None) -> dict[str, str]:
    """Resolve the ``storage.mapping`` entity-class → adapter-name table (athenaeum#429).

    Maps a wiki frontmatter ``type`` (``person``, ``pii``, …) onto the name of
    a storage adapter (``wiki-markdown-embedded``, ``excluded``, or a custom
    one). Returns an EMPTY dict when unset — the code default that keeps every
    class on the default wiki surface, so an unconfigured base is byte-identical
    (issue athenaeum#231: no seed in ``_DEFAULTS`` so this default stays reachable).
    Non-string keys/values and blank entries are dropped defensively.

    Moving a type into its own store (athenaeum#2620): after
    ``athenaeum storage move-type recipe --to recipes --apply`` the operator
    adds ``recipe: recipes`` under ``storage.mapping`` (the target adapter is
    defined under ``storage.adapters`` with its ``visibility``, see
    ``resolve_storage_adapters``). The move itself does not edit the config;
    the mapping is what routes NEW pages of the type to the store, while pages
    that already moved are found wherever they live. ``move-type`` is a dry run
    unless ``--apply`` is given and prints the exact ``--undo`` command that
    restores both repositories to their pre-move snapshots.
    """
    if not isinstance(config, dict):
        return {}
    storage_cfg = config.get("storage") or {}
    if not isinstance(storage_cfg, dict):
        return {}
    raw = storage_cfg.get("mapping")
    if not isinstance(raw, dict):
        return {}
    mapping: dict[str, str] = {}
    for cls, adapter_name in raw.items():
        if not isinstance(cls, str) or not cls.strip():
            continue
        if not isinstance(adapter_name, str) or not adapter_name.strip():
            continue
        mapping[cls.strip()] = adapter_name.strip()
    return mapping


def resolve_storage_routes(config: dict[str, Any] | None) -> Any:
    """Resolve the ``storage.routes`` table of routing rules (athenaeum#3166).

    Each rule is a mapping with ``page_type`` (or, in its place,
    ``sensitivity_class``), an optional ``fields`` list, and ``to``, one location
    name (``storage.adapters`` names plus the built-ins), written ``to: <name>`` or
    ``to: [<name>]``, or an empty list. A rule with ``fields`` sends those
    fields of that page type to the target, and the target must be a location
    marked ``sensitive: true``; a rule without ``fields`` sends the whole page
    type (the long form of a ``storage.mapping`` entry, which stays as the short
    form); a ``sensitivity_class`` rule gives the location for values recognised
    in free text and replaces the per-class lookup in ``sensitivity_routing``.
    A field named in a rule needs no value on any page: fields are declared by
    the operator and none is built in.
    The letter case of a page type does not matter, here or in ``storage.mapping``.

    **An empty ``to`` discards.** ``to: []`` marks what the rule names as private
    with nowhere to keep it, and the value is stored nowhere. A field rule with
    ``to: []`` drops those fields at compile (the rest of the page is written),
    makes the contact write and a field correction write nothing for them (a
    correction ends with the outcome ``discarded``, never reaches the decision
    queue, and leaves no value or value-derived id in the corrections ledger,
    the handoff note or a log), and a ``sensitivity_class`` rule with ``to: []``
    replaces each value recognised in free text with a fixed marker naming the
    class and saying the value was not stored, with no record written. A page
    type rule with ``to: []`` is not captured: the intake decision drops it,
    naming the rule. Each discard is counted per rule in the run summary (the
    ``discard`` phase), with no value and no hash of one. The same holds for a value
    that a privacy rule's detector flags on a compiled page: when any rule that flags
    it sends its field nowhere for that page, the value is cut before a model is asked
    about it. Only a rule discards: a field, page type or class that no rule names is
    ordinary content. **The limit:** this governs what the compile run writes. A
    value already in a raw file is not removed by it; that is the write-time screen
    and the screening phase.

    **One destination.** A rule names exactly one location, because one piece of
    information has one place; backups are the storage medium's job. A ``to`` that
    lists two or more names is refused at load, naming the rule and printing the fix
    (keep one, ``to: [<first>]``; reads already used the first). Multi-destination
    routes were removed (athenaeum#3526); for one release ``athenaeum doctor``
    still reads such a config and lists the copies it left on the other
    destinations, marking any the kept one lacks.

    **One place per thing.** ``storage.mapping``, ``storage.routes``,
    ``access.contact_details: {protect: <location>}`` and ``off_corpus.adapter`` are
    compiled into one placement table keyed by what is placed: a whole page type, a
    field (of one page type, or of every page type with ``page_type: "*"`` and
    ``fields``), a class of value, or erasure-class records. Two settings that place
    the same thing in different locations are refused at load, naming both settings
    and both locations and saying nothing was moved (athenaeum#3526). The same
    location from two settings is fine, except a page type named in both
    ``storage.routes`` and ``storage.mapping``. **A field rule wins over its page
    type's rule for that field.** The order for field ``F`` of page type ``T`` is the
    ``(T, F)`` rule, the rule for ``F`` on every page type, the rule for the whole of
    ``T``, then the value stays on the page. With the contact class mapped in
    ``storage.mapping``, the values the engine writes for the contact fields are placed
    at that location for every page type, and for a uid with no page, by a default
    rule, as they have been; a value already on a page stays there unless a rule names
    it, so a company page's own ``emails`` are not moved. The field list is in
    ``athenaeum.storage_settings.DEFAULT_CONTACT_RULE_FIELDS``. ``athenaeum doctor`` reports a
    conflict. Readers follow the table: a rule for a field on every page type moves
    that field's value on every page, and ``athenaeum.storage.field_destination``,
    ``record_destination`` and ``value_class_destination`` answer where a write goes.

    **A class with no rule is refused.** With ``sensitivity.routing.enabled`` on,
    every sensitivity class that has a recogniser and is not switched ``off``
    needs a ``sensitivity_class`` rule (or a ``storage.mapping`` entry), written
    as ``to: [<location>]`` or ``to: []``. Without one the run is refused at
    load with a message naming the rule to write. The built-in excluded
    location is no longer a fallback, and the value is not discarded.

    Returns the raw list (still primitive) or an EMPTY list when unset, the code
    default: nothing is routed unless a rule says so, so an unconfigured base is
    byte-identical. A value that is not a list is returned as is so that
    :func:`athenaeum.storage.configured_routes` can refuse it loudly with the key
    in the message. The rules are validated there (duplicate rules, a page type
    in both ``storage.routes`` and ``storage.mapping``, an unknown ``to``, a
    field rule whose target is not sensitive, a ``to`` of several names)
    and each raises ``StorageConfigError``. Records already on disk are read
    through a rule without being moved.
    """
    if not isinstance(config, dict):
        return []
    storage_cfg = config.get("storage") or {}
    if not isinstance(storage_cfg, dict):
        return []
    raw = storage_cfg.get("routes")
    if raw is None:
        return []
    return raw


def resolve_storage_adapters(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Resolve the ``storage.adapters`` custom-adapter definitions (athenaeum#429).

    Returns the raw (still-primitive) per-adapter mapping dicts keyed by adapter
    name; :func:`athenaeum.storage.available_adapters` validates each and builds
    the :class:`~athenaeum.storage.StorageAdapter` objects. Returns an EMPTY
    dict when unset — the built-in ``wiki-markdown-embedded`` and ``excluded``
    adapters are always available regardless. Non-string keys and non-mapping
    values are dropped defensively (a malformed entry is surfaced loudly later,
    at build time, with the adapter name in the message).

    An entry may set ``read_only: true`` (default ``false``; a non-boolean is
    rejected with ``StorageConfigError``) to declare the surface a read-only
    mount (athenaeum#2621), such as a clone of a shared git repository: it is
    pulled before each index build, indexed and served as compiled pages, and
    never written or pushed. Every write path refuses it with
    ``ReadOnlySurfaceError``.

    An entry that mounts a store with a ``_store/access.yaml`` declaration may
    carry ``store_id`` (athenaeum#2989), the id that declaration must carry. The
    install does not mount the store (it is not indexed or recalled, and nothing
    is deleted) when the ids differ, or when the declaration does not grant
    ``owner.asserter`` read. A store with no declaration mounts as before.

    An entry may carry an integer ``visibility`` (athenaeum#2619): how widely
    the surface is shared, higher = more widely shared, default 0 (the most
    private, same as the built-in wiki surface). A page may not link to a page
    on a lower-ranked surface, and pages on different surfaces are never merged.
    A negative or non-integer value is a ``StorageConfigError``. With no
    ``visibility`` declared anywhere nothing is refused.

    An entry may set ``opaque_filenames: true`` (athenaeum#3077; default ``false``;
    a non-boolean is a ``StorageConfigError``): every NEW page written to that
    surface is named ``<uid>.md`` instead of ``<uid>-<slug-of-name>.md``, so the
    store's file listing does not reveal whose records it holds. Pages already
    on disk keep their names; commit messages and page bodies are untouched; it
    is not encryption.

    An entry may set ``sensitive: true`` (athenaeum#3161; default ``false``; a
    non-boolean is a ``StorageConfigError``), marking the location a vault. A
    vault is a separate place with a read gate: a read of a value held there
    returns a redaction marker unless the caller sets the read flag. It is not
    encryption -- the files are plain text on disk, and anyone with file access
    reads them. A sensitive location is never in the main index, so an entry
    that sets ``sensitive: true`` with any ``corpus_policy`` capability true is
    a ``StorageConfigError``. The built-in ``excluded`` location is sensitive;
    the built-in wiki location is not and cannot be made so. A custom location
    outside the corpus keeps its read behaviour whether or not it is marked;
    ``athenaeum doctor`` warns for each one that holds routed fields but is
    unmarked.

    An entry may set ``history: git`` or ``history: none`` (athenaeum#3160) to
    override ``storage.history`` (see :func:`resolve_storage_history`) for that
    one location: a location that is its own git repository keeps its own
    history and its own remote while the rest of the installation has none, or
    the reverse. Unset, it follows the installation; any other value is a
    ``StorageConfigError``. Under ``none`` that location has no restore point,
    no undo, and no history-based commands.

    A per-type store that ``athenaeum storage move-type`` moves pages into
    (athenaeum#2620) is an entry with ``embedded: true`` whose ``surface_root``
    is a directory that is its OWN git repository (not the wiki's), e.g.::

        storage:
          adapters:
            recipes:
              backing_store: markdown
              surface_root: /srv/shared/recipes   # a git repository
              corpus_policy: {embedded: true, recallable: true}
              visibility: 1                        # more widely shared than wiki (0)
          mapping:
            recipe: recipes                        # see storage.mapping

    ``visibility`` is what the store-link rule reads: once moved, a ``recipe``
    page may link to nothing on a lower-ranked surface (the wiki, rank 0).

    ``surface_root`` is relative to the knowledge root; an absolute path (or one
    starting with ``~``) is used as-is, so a mount may live anywhere on disk. A
    second install that only READS a shared repository declares its clone
    ``read_only`` (see ``docs/guides/shared-store-reader.md``; the whole setup from
    both sides, with the store declaration, is ``docs/guides/shared-page-type.md``)::

        storage:
          adapters:
            shared-recipes:
              backing_store: markdown
              surface_root: ~/shared-recipes   # the clone
              read_only: true                  # pulled and indexed, never written
              visibility: 1
              # sync_mode: fast_forward        # optional: never merge, even if the
              #                                # store declares sync.mode: integrate
              corpus_policy: {embedded: true, recallable: true}
          mapping:
            recipe: shared-recipes
    """
    if not isinstance(config, dict):
        return {}
    storage_cfg = config.get("storage") or {}
    if not isinstance(storage_cfg, dict):
        return {}
    raw = storage_cfg.get("adapters")
    if not isinstance(raw, dict):
        return {}
    adapters: dict[str, dict[str, Any]] = {}
    for name, definition in raw.items():
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(definition, dict):
            continue
        adapters[name.strip()] = definition
    return adapters


def resolve_sensitivity_classes(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Resolve the ``sensitivity.classes`` class-definition blocks (athenaeum#910, S1b).

    Returns the raw (still-unvalidated) per-class mapping dicts keyed by class
    name; :func:`athenaeum.sensitivity.available_classes` validates each,
    resolves ``inherits`` chains, and builds the
    :class:`~athenaeum.sensitivity.SensitivityClass` objects. Returns an EMPTY
    dict when unset — the shipped built-in ``pii`` class (defined in
    :data:`athenaeum.sensitivity._BUILTIN_CLASSES`, not here — this dict's
    own source-of-truth rule, §2.4 of ``docs/design/sensitivity-class-vocabulary.md``)
    is still resolved by ``available_classes`` regardless, so this resolver is
    NOT seeded in ``_DEFAULTS``: seeding it here would make the code default
    unreachable, the exact athenaeum#187 regression that rule exists to
    prevent. Non-string keys and non-mapping values are dropped defensively
    (a malformed entry is surfaced loudly later, at build time, with the
    class name in the message — same posture as :func:`resolve_storage_adapters`).
    """
    if not isinstance(config, dict):
        return {}
    sensitivity_cfg = config.get("sensitivity") or {}
    if not isinstance(sensitivity_cfg, dict):
        return {}
    raw = sensitivity_cfg.get("classes")
    if not isinstance(raw, dict):
        return {}
    classes: dict[str, dict[str, Any]] = {}
    for name, definition in raw.items():
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(definition, dict):
            continue
        classes[name.strip()] = definition
    return classes


VALID_SENSITIVITY_ROUTING_ACTIONS = ("route", "off")

#: The sensitivity class that holds contact details: the built-in class whose
#: recognisers are ``email``, ``phone`` and ``street-address``
#: (:data:`athenaeum.sensitivity._BUILTIN_CLASSES`). ``access.contact_details``
#: decides where its values live (athenaeum#3304).
CONTACT_DETAILS_CLASS = "pii"

#: The same class, for the storage package, which names no kind of information: the class
#: whose place decides where the attribution files go and whether they are committed.
PRIVATE_RECORD_CLASS = CONTACT_DETAILS_CLASS

#: The rule name a ``contact_details: {protect: <location>}`` route decision
#: carries, so a reader can tell it from a ``storage.routes`` rule.
CONTACT_DETAILS_PROTECT_RULE = "access.contact_details.protect"

#: The fields the default contact rule places: the contact field names the
#: contact writers handle (:data:`athenaeum.pii.BUILTIN_CONTACT_FIELDS` lists the
#: same four; ``tests/storage/test_placement.py`` keeps the two equal). The
#: placement table in :mod:`athenaeum.storage.placement` holds no field name of its
#: own: this list is the one place the default rule gets them (athenaeum#3526).
DEFAULT_CONTACT_RULE_FIELDS: tuple[str, ...] = (
    "emails",
    "phones",
    "former_emails",
    "alt_emails",
)

#: The page-type key of a rule that covers every page type (and a uid with no page).
ALL_PAGE_TYPES = "*"

#: The scope of a rule that places the values the engine writes for an owner, and
#: does not move a value already on a page: the page keeps it unless a rule names the
#: field of that page type (or every page type, written by the user). The default
#: contact rule has this scope, so a company page's own ``emails`` stay on the page
#: while a contact value written for the same company is placed (athenaeum#3526).
SCOPE_WRITTEN = "written"

#: The scope of a rule that places a field wherever it is found, on a page or written.
SCOPE_ANY = "any"

#: The read mapping the removed ``storage.excluded_read_mapping`` shipped with: a
#: ``person`` page's record was held under the ``pii`` class. Kept only to translate a
#: configuration that still sets the removed keys, and by
#: :mod:`athenaeum.vault_declaration`, which prints rules for a configuration that
#: never named it. Re-exported by :mod:`athenaeum.storage`.
PREVIOUS_READ_MAPPING: dict[str, str] = {"person": "pii"}


def known_class_fields(surface_class: str) -> tuple[str, ...]:
    """The fields a mapped class is known to hold; empty for a class with no known list.

    Only the contact class has one (athenaeum#3998). An empty answer means nothing
    narrower than the whole record can be said to cover the class.
    """
    return DEFAULT_CONTACT_RULE_FIELDS if surface_class == CONTACT_DETAILS_CLASS else ()


def default_field_rules(
    config: dict[str, Any] | None,
) -> tuple[tuple[tuple[str, ...], str, str, str], ...]:
    """The default all-types field rules: ``(fields, location, setting, scope)`` (athenaeum#3526).

    Today's contact handling kept as an explicit rule: with the contact class
    (:data:`CONTACT_DETAILS_CLASS`) mapped in ``storage.mapping``, the contact
    writers put the contact fields of every page type, and of a uid with no page,
    at that location. This returns that as a rule for the placement table, so the
    table says what the writers do. Its scope is :data:`SCOPE_WRITTEN`: a value
    already in a page's frontmatter stays on the page, as it does today. Empty when
    the class is not mapped (the values stay where they are written). *setting*
    names the key it comes from.
    """
    location = resolve_storage_mapping(config).get(CONTACT_DETAILS_CLASS)
    if location is None:
        return ()
    return (
        (
            DEFAULT_CONTACT_RULE_FIELDS,
            location,
            f"storage.mapping.{CONTACT_DETAILS_CLASS}",
            SCOPE_WRITTEN,
        ),
    )


def resolve_privacy_rules(config: dict[str, Any] | None) -> Any:
    """The ``privacy`` block that holds ``privacy.rules``, as written (athenaeum#3998).

    ``None`` when there is none. ``athenaeum.storage.load_config`` adds one rule for
    each ``privacy-rules/*.yaml`` file of the knowledge root.
    :mod:`athenaeum.privacy_rules` validates the block.

    Precedence: yaml ``privacy.rules`` > code default (no written rules; the shipped
    rule still applies). No environment variable.

    ``privacy.labels`` (``key``, ``order``, ``unlabelled``, ``private_part.store``) keeps
    a note with a stricter label off a looser page, and keeps such a note out of commits
    of ``raw/`` whatever ``librarian.hold_unscreened_raw`` says; see
    :mod:`athenaeum.page_labels`. Without ``order``, ``unlabelled`` and ``private_part``
    it does neither. ``key`` alone names the frontmatter field that rules with
    ``select: {label: ...}`` read.
    """
    return config.get("privacy") if isinstance(config, dict) else None


def class_shorthand_rules(
    config: dict[str, Any] | None,
) -> tuple[tuple[str, str, str], ...]:
    """The settings that are shorthands for a class-of-value route: ``(class, location, setting)``.

    ``access.contact_details: {protect: <location>}`` is the route
    ``{sensitivity_class: pii, to: <location>}`` under another name; it is compiled
    here so the storage layer holds no setting of its own for it (athenaeum#3526).
    ``readable`` and no choice at all yield nothing.

    Raises:
        ValueError: ``access.contact_details`` is malformed (see
            :func:`resolve_contact_details`).
    """
    choice = resolve_contact_details(config)
    if choice is not None and choice[0] == "protect" and choice[1] is not None:
        return ((CONTACT_DETAILS_CLASS, choice[1], CONTACT_DETAILS_PROTECT_RULE),)
    return ()


def resolve_contact_details(config: dict[str, Any] | None) -> tuple[str, str | None] | None:
    """The deployment's ``access.contact_details`` choice (athenaeum#3304).

    Returns ``("protect", <location>)`` when the access block routes
    contact-class values to a vault location, ``("readable", None)`` when it
    switches routing off for them (new values stay where they are written),
    and ``None`` when no choice is written (no ``access:`` block, or one without
    the key). The full block is validated by
    :func:`athenaeum.access.load_policy`; this resolver reads only the one key,
    so the storage seam can honour it without importing the access package.

    Raises :class:`SensitivityRoutingConfigError` for a value that is neither
    ``readable`` nor a mapping with exactly one key, ``protect``, naming a
    location: an unreadable choice must never fall through to "not protected".
    """
    if not isinstance(config, dict):
        return None
    section = config.get("access")
    if not isinstance(section, dict) or "contact_details" not in section:
        return None
    value = section["contact_details"]
    if value == "readable":
        return ("readable", None)
    if isinstance(value, dict) and set(value) == {"protect"}:
        location = value["protect"]
        if isinstance(location, str) and location.strip():
            return ("protect", location.strip())
    raise SensitivityRoutingConfigError(
        f"access.contact_details={value!r} is invalid; expected 'readable' or "
        "{protect: <location>}."
    )


class SensitivityRoutingConfigError(ValueError):
    """Raised when the ``sensitivity.routing`` config block is invalid.

    Mirrors :class:`athenaeum.screening.ScreeningConfigError` /
    :class:`athenaeum.storage.StorageConfigError` /
    :class:`athenaeum.sensitivity.SensitivityConfigError`: loud by design. A
    malformed ``enabled`` flag or an unknown per-class ``action`` must never
    silently fall back to a default — that could route (or fail to route) a
    sensitivity class the operator did not intend.
    """


def resolve_sensitivity_routing(config: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve the ``sensitivity.routing`` config surface (athenaeum#949 design note §8).

    Slice 1/4 of athenaeum#949's design note (`docs/design/sensitivity-value-routing.md`).

    Returns ``{"enabled": bool, "classes": {<name>: {"action": "route"|"off"}}}``.
    A separate axis from :func:`resolve_sensitivity_classes` (athenaeum#910's
    own ``sensitivity.classes.*`` — the *definition* of a class): this block
    decides whether a matched class gets intercepted at intake, so a class
    can be defined without being routed. This slice adds no behavior on its
    own — nothing reads this resolver yet (issue athenaeum#1022; see
    athenaeum#1023-athenaeum#1025 for the slices that do).

    Precedence per the module convention (env > yaml > default, no seed in
    ``_DEFAULTS`` so the code default stays reachable):
    ``ATHENAEUM_SENSITIVITY_ROUTING_ENABLED`` env (``true``/``false``,
    case-insensitive) > ``sensitivity.routing.enabled`` yaml > ``False``
    (dark by default — the whole stage is a no-op, byte-identical to
    pre-athenaeum#949 behavior, until an operator opts in).

    Each entry under ``sensitivity.routing.classes.<name>`` may set
    ``action`` to ``"route"`` or ``"off"``; when a class block is present but
    ``action`` is unset, it defaults to ``"route"`` (defining a class and
    turning routing on is read as "protect it" unless the operator
    explicitly opts the class out). A yaml boolean true (an unquoted ``on`` or
    ``yes``) means ``"route"``. A boolean false (an unquoted ``off`` or ``no``)
    is refused, because it used to be ignored and left the class routed; so is
    any other value that is not text (athenaeum#3998).

    ``access.contact_details: {protect: <location>}`` (athenaeum#3304) forces
    the contact class (:data:`CONTACT_DETAILS_CLASS`) to ``route``. With the
    switch otherwise off it sets ``enabled`` and switches every other defined
    class ``off``, so only contact details are routed. ``access.contact_details:
    readable`` sets the contact class to ``off``: its values are not routed, even
    when ``sensitivity.routing.enabled`` is on and a ``storage.routes`` rule names
    the class. Either choice overrides ``sensitivity.routing.classes.<contact
    class>``.

    Raises :class:`SensitivityRoutingConfigError` on a malformed ``enabled``
    value (yaml value that isn't a bool, or an env value that isn't
    ``true``/``false``), a malformed ``access.contact_details``, or an unknown
    per-class ``action`` — fail loud, no
    silent fallback, matching :class:`athenaeum.screening.ScreeningConfigError`
    / :class:`athenaeum.storage.StorageConfigError`'s existing posture.
    """
    enabled = False
    classes: dict[str, dict[str, str]] = {}

    if isinstance(config, dict):
        sensitivity_cfg = config.get("sensitivity")
        if isinstance(sensitivity_cfg, dict):
            routing_cfg = sensitivity_cfg.get("routing")
            if isinstance(routing_cfg, dict):
                raw_enabled = routing_cfg.get("enabled")
                if isinstance(raw_enabled, bool):
                    enabled = raw_enabled
                elif raw_enabled is not None:
                    raise SensitivityRoutingConfigError(
                        f"sensitivity.routing.enabled={raw_enabled!r} is "
                        "invalid; expected a boolean."
                    )

                raw_classes = routing_cfg.get("classes")
                if isinstance(raw_classes, dict):
                    for name, definition in raw_classes.items():
                        if not isinstance(name, str) or not name.strip():
                            continue
                        class_name = name.strip()
                        action = "route"
                        if isinstance(definition, dict):
                            raw_action = definition.get("action")
                            if raw_action is False:
                                # Unquoted ``off`` is YAML for false. It was ignored, so
                                # reading it either way now would be a silent change.
                                raise SensitivityRoutingConfigError(
                                    f"sensitivity.routing.classes.{class_name}.action is "
                                    "false (an unquoted off or no). It was ignored until "
                                    "now and the class was still routed. Write action: "
                                    '"off", in quotes, to stop routing it, or action: '
                                    "route to keep it."
                                )
                            if raw_action is True:
                                action = "route"
                            elif isinstance(raw_action, str):
                                action = raw_action.strip().lower() or action
                            elif raw_action is not None:
                                action = raw_action
                        if action not in VALID_SENSITIVITY_ROUTING_ACTIONS:
                            raise SensitivityRoutingConfigError(
                                f"sensitivity.routing.classes.{class_name}."
                                f"action={action!r} is invalid; expected one "
                                f"of {VALID_SENSITIVITY_ROUTING_ACTIONS}."
                            )
                        classes[class_name] = {"action": action}

    env = os.environ.get("ATHENAEUM_SENSITIVITY_ROUTING_ENABLED")
    if env is not None and env.strip():
        try:
            enabled = env_bool("ATHENAEUM_SENSITIVITY_ROUTING_ENABLED", enabled, strict=True)
        except ValueError as exc:
            raise SensitivityRoutingConfigError(
                f"ATHENAEUM_SENSITIVITY_ROUTING_ENABLED={env!r} is invalid; "
                "expected 1/true/yes/on or 0/false/no/off."
            ) from exc

    # athenaeum#3304: ``access.contact_details`` is the operator's explicit choice for the
    # contact class and is authoritative over ``sensitivity.routing.classes.pii`` either way.
    # ``protect`` routes the class whatever the global switch says; when the switch is off it
    # turns routing on for that class alone (every other defined class is switched off, so it is
    # screened exactly as it was before). ``readable`` switches the class ``off``, so no value of
    # it is routed, whatever a ``storage.routes`` rule for it says.
    choice = resolve_contact_details(config)
    if choice is not None and choice[0] == "protect":
        if not enabled:
            enabled = True
            others = set(classes) | set(resolve_sensitivity_classes(config))
            for name in others - {CONTACT_DETAILS_CLASS}:
                classes[name] = {"action": "off"}
        classes[CONTACT_DETAILS_CLASS] = {"action": "route"}
    elif choice is not None:
        classes[CONTACT_DETAILS_CLASS] = {"action": "off"}

    return {"enabled": enabled, "classes": classes}


def resolve_pii_scan_exclude(config: dict[str, Any] | None) -> list[str]:
    """Resolve ``storage.pii_scan_exclude`` — extra PII-scan filename exclusions (athenaeum#1273).

    ``storage lint-pii`` walks every file under ``wiki/`` (and, separately,
    ``raw/``) looking for inline emails/phones. A handful of files are
    machine-generated audit logs whose content is regenerated wholesale on a
    schedule — ``_shape_rule_dispositions.jsonl`` is the confirmed case: a
    341+ MB log of epoch-millisecond timestamps that the phone-axis detector
    misreads by the hundred-thousand, and whose distinct-value set never
    stabilises (fresh timestamps nightly), so no allowlist entry can ever
    absorb it. This is the OPERATOR'S list of ADDITIONAL filenames (matched
    by name only, not full path) to exclude beyond the shipped default —
    mirrors :func:`resolve_google_contact_keys`'s shape exactly: the code
    default (:data:`athenaeum.pii.DEFAULT_PII_SCAN_EXCLUDE_FILENAMES`) is
    additive and lives there, not here, so an unconfigured base still
    protects itself with no seed in ``_DEFAULTS`` (issue athenaeum#231).
    Returns an empty list when unset. Non-string entries and blank entries
    are dropped defensively.

    ::

        storage:
          pii_scan_exclude:
            - _some_other_machine_log.jsonl
    """
    if not isinstance(config, dict):
        return []
    storage_cfg = config.get("storage") or {}
    if not isinstance(storage_cfg, dict):
        return []
    raw = storage_cfg.get("pii_scan_exclude")
    if not isinstance(raw, list):
        return []
    return [n.strip() for n in raw if isinstance(n, str) and n.strip()]


class PiiHazardClassifierConfigError(ValueError):
    """Raised by :func:`resolve_pii_hazard_classifier_mode` on an unknown mode.

    Mirrors :class:`SensitivityRoutingConfigError` / ``ScreeningConfigError``
    / ``StorageConfigError``: a misrouted knob must be unconfigurable, not
    silently broken (issue athenaeum#2063).
    """


#: Mode vocabulary this knob resolves to. ``prefilter`` landed with issue
#: athenaeum#2064; any value outside this tuple still raises
#: :class:`PiiHazardClassifierConfigError` naming the key.
_PII_HAZARD_CLASSIFIER_VALID_MODES = ("none", "shadow", "prefilter")


def resolve_pii_hazard_classifier_mode(config: dict[str, Any] | None) -> str:
    """``pii.hazard_classifier.mode`` (env ``ATHENAEUM_PII_HAZARD_CLASSIFIER_MODE``,
    default ``"none"``).

    Issue athenaeum#2063 (Vitruvius design): gates whether Maya (a local
    yes/no cross-encoder) scores the post-allowlist email/phone tokens
    ``storage lint-pii`` and ``merges recompare`` already found via regex.

    - ``"none"`` (the default) is byte-identical to pre-athenaeum#2063
      behaviour: no scoring, no ledger, no classifier import.
    - ``"shadow"`` scores those tokens and appends one ledger line per
      token under the cache directory — it never changes a verdict or the
      gate's exit code.
    - ``"prefilter"`` (issue athenaeum#2064, operator ruling of 2026-10-25)
      lets the model DECIDE a candidate, but only on the phone axis and
      only outside the abstention band: a PHONE-shaped candidate that is a
      bare 10-to-12-digit identifier run clears the regex flag below the
      band and keeps it above, while anything inside the band — and every
      EMAIL-shaped candidate, in every mode — stays regex-decided. The
      shadow adjudication found Maya wrong on every email-axis "no" and
      right on every phone-axis one, which is exactly why the axes differ.
      An allowlist entry and a sticky off-corpus "is PII" verdict both
      still win over any score.

    An unrecognized value raises :class:`PiiHazardClassifierConfigError`
    naming the key — env beats yaml beats default, mirroring
    :func:`athenaeum.decision_provider.resolve_decision_provider`.
    """
    env = os.environ.get("ATHENAEUM_PII_HAZARD_CLASSIFIER_MODE")
    if env is not None and env.strip():
        mode = env.strip().lower()
        source = "env ATHENAEUM_PII_HAZARD_CLASSIFIER_MODE"
    else:
        mode = "none"
        source = "default"
        if isinstance(config, dict):
            pii_cfg = config.get("pii")
            if isinstance(pii_cfg, dict):
                hazard_cfg = pii_cfg.get("hazard_classifier")
                if isinstance(hazard_cfg, dict):
                    raw_mode = hazard_cfg.get("mode")
                    if isinstance(raw_mode, str) and raw_mode.strip():
                        mode = raw_mode.strip().lower()
                        source = "yaml pii.hazard_classifier.mode"
    if mode not in _PII_HAZARD_CLASSIFIER_VALID_MODES:
        raise PiiHazardClassifierConfigError(
            f"unknown pii.hazard_classifier.mode {mode!r} (from {source}); "
            f"valid values are: {', '.join(_PII_HAZARD_CLASSIFIER_VALID_MODES)}"
        )
    return mode


def resolve_pii_hazard_classifier_weights_path(config: dict[str, Any] | None) -> str | None:
    """``pii.hazard_classifier.weights_path`` (env ``ATHENAEUM_MAYA_WEIGHTS_PATH``, default unset).

    The local Maya weights directory (issue athenaeum#2063). Reuses the
    eval script's existing env var name
    (``scripts/eval_maya_pii_hazard.py:WEIGHTS_PATH_ENV``) rather than
    inventing a second one for the same artifact. Unset means the classifier
    is unavailable and every mode falls back to regex-only — there is no
    implicit download, ever, and no path default: the only paths that exist
    today sit under lane scratch (``~/.local/state/occam-lanes/``), which
    must never become a code default.
    """
    env = os.environ.get("ATHENAEUM_MAYA_WEIGHTS_PATH")
    if env is not None and env.strip():
        return env.strip()
    if isinstance(config, dict):
        pii_cfg = config.get("pii")
        if isinstance(pii_cfg, dict):
            hazard_cfg = pii_cfg.get("hazard_classifier")
            if isinstance(hazard_cfg, dict):
                raw = hazard_cfg.get("weights_path")
                if isinstance(raw, str) and raw.strip():
                    return raw.strip()
    return None


def resolve_pii_hazard_classifier_interpreter(config: dict[str, Any] | None) -> str | None:
    """``pii.hazard_classifier.interpreter`` (env ``ATHENAEUM_MAYA_PYTHON``, default unset).

    A Python interpreter with ``torch``/``transformers`` installed, that
    :class:`athenaeum.yesno.SubprocessYesNoScorer` launches as a CHILD
    process (issue athenaeum#2063) — keeps those packages out of the deploy
    venv and out of this process's own crash domain. Unset means the
    classifier is unavailable and every mode falls back to regex-only.
    """
    env = os.environ.get("ATHENAEUM_MAYA_PYTHON")
    if env is not None and env.strip():
        return env.strip()
    if isinstance(config, dict):
        pii_cfg = config.get("pii")
        if isinstance(pii_cfg, dict):
            hazard_cfg = pii_cfg.get("hazard_classifier")
            if isinstance(hazard_cfg, dict):
                raw = hazard_cfg.get("interpreter")
                if isinstance(raw, str) and raw.strip():
                    return raw.strip()
    return None


def resolve_pii_hazard_classifier_timeout_secs(config: dict[str, Any] | None) -> float:
    """``pii.hazard_classifier.timeout_secs`` (yaml only, default ``300.0``).

    A whole-batch bound on the out-of-process Maya worker (issue
    athenaeum#2063) — expiry means the batch is unavailable, never a partial
    score. No env override is offered for this knob (the interpreter and
    weights paths are the operator-facing knobs that matter at startup; this
    is a tuning value). A non-numeric yaml value falls back to the default
    with a WARNING, mirroring :func:`env_number`'s malformed-value policy
    for every other numeric knob in this module.
    """
    default = 300.0
    if not isinstance(config, dict):
        return default
    pii_cfg = config.get("pii")
    if not isinstance(pii_cfg, dict):
        return default
    hazard_cfg = pii_cfg.get("hazard_classifier")
    if not isinstance(hazard_cfg, dict):
        return default
    raw = hazard_cfg.get("timeout_secs")
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "Ignoring malformed pii.hazard_classifier.timeout_secs=%r (expected a "
            "number); falling back to the default.",
            raw,
        )
        return default


def resolve_off_corpus_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the off-corpus indexable-store master switch (issue athenaeum#984). DEFAULT OFF.

    Gates the ENTIRE off-corpus subsystem (:mod:`athenaeum.off_corpus`): with
    this off, :func:`athenaeum.librarian.reindex` never touches a second
    index, ``recall`` never federates a second result set, and
    :func:`athenaeum.verdicts.record_pair_decision` keeps its pre-athenaeum#984
    behavior of refusing (not writing) an erasure-class pair — byte-identical
    to before this issue existed. Mirrors :func:`resolve_verdict_ledger_enabled`'s
    shape exactly: env ``ATHENAEUM_OFF_CORPUS_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``off_corpus.enabled`` > default ``False``. No seed
    in ``_DEFAULTS`` (issue athenaeum#231's precedent). Non-bool yaml values and
    unrecognized env strings log a warning and fall through to the next source.
    """
    env_value = env_bool("ATHENAEUM_OFF_CORPUS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("off_corpus")
        if isinstance(cfg, dict):
            raw = cfg.get("enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_off_corpus_adapter_name(config: dict[str, Any] | None) -> str | None:
    """Resolve the off-corpus adapter name from ``off_corpus.adapter``: the
    ``storage.adapters`` entry name that backs the off-corpus
    purgeable surface (issue athenaeum#984). yaml-only, no env var — a physical
    surface name is not the shape of knob this repo's env-var convention
    covers (mirrors ``storage.mapping``/``storage.adapters`` themselves,
    which are also yaml-only). Returns ``None`` when unset; a ``None`` name
    with :func:`resolve_off_corpus_enabled` true is a configuration error
    :mod:`athenaeum.off_corpus` raises loudly (D6: fail closed, loudly) —
    this resolver itself stays defensive/non-raising like every other
    resolver in this module.
    """
    if isinstance(config, dict):
        cfg = config.get("off_corpus")
        if isinstance(cfg, dict):
            raw = cfg.get("adapter")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return None


# ---------------------------------------------------------------------------
# Erasure retention packs (issue athenaeum#985, AC9)
# ---------------------------------------------------------------------------


def resolve_retention_pack_selection(config: dict[str, Any] | None) -> str:
    """Resolve which retention pack is ACTIVE (issue athenaeum#985, AC9).

    Precedence: env ``ATHENAEUM_RETENTION_PACK`` > yaml ``erasure.retention_pack``
    > default ``"us-default"``. This is the SELECTION axis only — it names
    which pack (of :func:`athenaeum.erasure.available_retention_packs`'s
    result) governs; the pack's own rule table is a separate axis
    (:func:`resolve_retention_pack_overrides`), mirroring how
    :func:`resolve_sensitivity_routing` keeps "is a class routed" separate
    from :func:`resolve_sensitivity_classes`' "what does the class contain."
    An empty/whitespace-only override at either tier is treated as unset.
    """
    env = os.environ.get("ATHENAEUM_RETENTION_PACK")
    if env and env.strip():
        return env.strip()
    if isinstance(config, dict):
        erasure_cfg = config.get("erasure")
        if isinstance(erasure_cfg, dict):
            raw = erasure_cfg.get("retention_pack")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return "us-default"


def resolve_retention_pack_overrides(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Resolve ``erasure.retention_packs.<name>`` operator-authored pack overrides/additions.

    Returns the RAW (still-unvalidated) per-pack mapping dicts keyed by pack
    name — :func:`athenaeum.erasure.available_retention_packs` validates each
    and builds the :class:`~athenaeum.erasure.RetentionPack` objects, exactly
    mirroring :func:`resolve_sensitivity_classes`'s split with
    :func:`athenaeum.sensitivity.available_classes`. Returns an EMPTY dict
    when unset — the two packaged packs (``us-default``, ``eu-gdpr``) are
    still resolved regardless, from ``src/athenaeum/retention_packs/*.yaml``,
    not from this function — so this resolver is NOT seeded in
    ``_DEFAULTS`` (issue athenaeum#231's rule: seeding here would make the
    packaged-file default unreachable). Non-string keys and non-mapping
    values are dropped defensively; a malformed entry surfaces loudly later,
    at pack-build time, with the pack name in the message.
    """
    if not isinstance(config, dict):
        return {}
    erasure_cfg = config.get("erasure") or {}
    if not isinstance(erasure_cfg, dict):
        return {}
    raw = erasure_cfg.get("retention_packs")
    if not isinstance(raw, dict):
        return {}
    packs: dict[str, dict[str, Any]] = {}
    for name, definition in raw.items():
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(definition, dict):
            continue
        packs[name.strip()] = definition
    return packs


# ---------------------------------------------------------------------------
# Redaction-ledger location and erasure key source (issue athenaeum#3477)
# ---------------------------------------------------------------------------

#: The accepted values of ``erasure.redaction_ledger``. The ledger is always written
#: through the store's ``ledgers`` namespace, so it travels with backups, restores and
#: other machines. ``machine``, which kept it in the cache dir, is retired
#: (athenaeum#3662): still accepted so a configuration keeps loading, it writes the
#: store and :mod:`athenaeum.erasure` logs it as retired.
REDACTION_LEDGER_LOCATIONS: tuple[str, ...] = ("store", "machine")

#: The ``erasure.key_source.type`` values that have an implementation. A type outside
#: this tuple is refused, never replaced by the local file. ``keychain`` and
#: ``1password`` are athenaeum#3498. :mod:`athenaeum.erasure` registers one source class
#: per entry (a test pins the two together).
IMPLEMENTED_KEY_SOURCE_TYPES: tuple[str, ...] = ("local-file", "keychain", "1password")

#: The keys each ``erasure.key_source.type`` takes besides ``type`` itself.
_KEY_SOURCE_OPTIONS: dict[str, tuple[str, ...]] = {
    "local-file": ("path",),
    "keychain": (),
    "1password": ("ref",),
}

#: The 1Password item reference scheme (``op://<vault>/<item>/<field>``).
_OP_REF_SCHEME = "op://"

#: The default and only implemented key source type.
DEFAULT_KEY_SOURCE_TYPE = "local-file"


def resolve_redaction_ledger_location(config: dict[str, Any] | None) -> str:
    """Resolve ``erasure.redaction_ledger`` (issue athenaeum#3477): ``store`` or ``machine``.

    Both write the store since athenaeum#3662; ``machine`` is retired and only validated.

    Precedence: env ``ATHENAEUM_REDACTION_LEDGER`` > yaml ``erasure.redaction_ledger`` >
    default ``"store"``; an empty or whitespace-only value at either tier counts as unset
    (the :func:`resolve_retention_pack_selection` convention). Any other value raises
    :class:`StorageConfigError`: a misspelt location must never fall back to a default,
    because ``machine`` for ``store`` (or the reverse) decides whether erasure history
    survives a restore. Not seeded in ``_DEFAULTS`` (issue athenaeum#231).
    """
    env = os.environ.get("ATHENAEUM_REDACTION_LEDGER")
    if env is not None and env.strip():
        raw: Any = env.strip()
        source = "ATHENAEUM_REDACTION_LEDGER"
    else:
        erasure_cfg = config.get("erasure") if isinstance(config, dict) else None
        raw = erasure_cfg.get("redaction_ledger") if isinstance(erasure_cfg, dict) else None
        source = "erasure.redaction_ledger"
        if isinstance(raw, str) and not raw.strip():
            raw = None
        if raw is None:
            return "store"
    if not isinstance(raw, str) or raw.strip() not in REDACTION_LEDGER_LOCATIONS:
        raise StorageConfigError(
            f"{source} must be one of {list(REDACTION_LEDGER_LOCATIONS)}, got {raw!r}"
        )
    return raw.strip()


class ErasureKeySourceSpec(NamedTuple):
    """The validated ``erasure.key_source`` block."""

    type: str
    #: The key file the operator named, absolute and ``~``-expanded; ``None`` is the cache default.
    path: Path | None


def resolve_erasure_key_source(config: dict[str, Any] | None) -> ErasureKeySourceSpec:
    """Resolve and validate ``erasure.key_source`` (issue athenaeum#3477).

    ``type`` defaults to ``local-file``; for it an optional ``path`` names the key file
    (absolute after ``~`` expansion). ``keychain`` keeps the key in the macOS login
    keychain under a fixed service and account and takes no other key. ``1password`` keeps
    it in the 1Password item that ``ref`` names (``op://<vault>/<item>/<field>``, required,
    read through the ``op`` command line; see :func:`erasure_key_source_ref`). Refused with
    :class:`StorageConfigError`:

    * a block that is not a mapping, or carries a key this type does not take;
    * a ``type`` with no implementation (any name other than ``local-file``, ``keychain``
      and ``1password``). There is no fallback to the local file: an operator who asked for
      a keychain key must never silently get a file;
    * a ``1password`` block without a well-formed ``ref``;

    The co-location refusal (a ``local-file`` key inside a store location while the
    redaction ledger is in the store) needs the store roots, so it lives in
    ``athenaeum.erasure.key_source_from_config``, which every key consumer goes through.

    Not seeded in ``_DEFAULTS`` (issue athenaeum#231).
    """
    erasure_cfg = config.get("erasure") if isinstance(config, dict) else None
    raw = erasure_cfg.get("key_source") if isinstance(erasure_cfg, dict) else None
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise StorageConfigError(
            f"erasure.key_source must be a mapping with a 'type', got {type(raw).__name__}"
        )
    type_raw = raw.get("type", DEFAULT_KEY_SOURCE_TYPE)
    if not isinstance(type_raw, str) or not type_raw.strip():
        raise StorageConfigError(
            f"erasure.key_source.type must be a non-empty string, got {type_raw!r}"
        )
    source_type = type_raw.strip()
    if source_type not in IMPLEMENTED_KEY_SOURCE_TYPES:
        raise StorageConfigError(
            f"erasure.key_source.type {source_type!r} has no implementation and is refused "
            f"(implemented: {list(IMPLEMENTED_KEY_SOURCE_TYPES)}). The key is not falling "
            "back to the local file"
        )
    allowed = ("type", *_KEY_SOURCE_OPTIONS[source_type])
    unknown = sorted(str(k) for k in raw if k not in allowed)
    if unknown:
        takes = " and ".join(repr(k) for k in allowed)
        raise StorageConfigError(
            f"erasure.key_source: type {source_type!r} takes only {takes}, got {unknown}"
        )
    if source_type == "1password":
        erasure_key_source_ref(config)
    path: Path | None = None
    path_raw = raw.get("path")
    if path_raw is not None:
        if not isinstance(path_raw, str) or not path_raw.strip():
            raise StorageConfigError(f"erasure.key_source.path must be a path string: {path_raw!r}")
        path = Path(path_raw.strip()).expanduser()
        if not path.is_absolute():
            raise StorageConfigError(
                f"erasure.key_source.path must be absolute (after ~ expansion), got {path_raw!r}"
            )
        try:
            # '..' after a symlink would name one place to a check and another to the
            # writer (athenaeum#3505): refuse it here, before any consumer sees the path.
            path = local.physical_normalize(path)
        except local.LocalRefusal as exc:
            raise StorageConfigError(
                f"erasure.key_source.path {path_raw!r} is refused: '..' cannot be resolved "
                "to the same place by the kernel and by a textual collapse. Write the "
                "directory's real path without '..'"
            ) from exc
    return ErasureKeySourceSpec(source_type, path)


def erasure_key_source_ref(config: dict[str, Any] | None) -> str:
    """The validated ``erasure.key_source.ref`` of a ``1password`` source (athenaeum#3498).

    ``op://<vault>/<item>/<field>``: exactly three non-empty parts, none with whitespace or
    control characters, so the vault, the item and the field can be named to ``op`` one by
    one. Raises :class:`StorageConfigError` for anything else, including a source of another
    type. The reference is the operator's own item name, not a secret.
    """
    erasure_cfg = config.get("erasure") if isinstance(config, dict) else None
    raw = erasure_cfg.get("key_source") if isinstance(erasure_cfg, dict) else None
    if not isinstance(raw, dict) or str(raw.get("type", "")).strip() != "1password":
        raise StorageConfigError("erasure.key_source.ref belongs to type '1password' only")
    ref_raw = raw.get("ref")
    if not isinstance(ref_raw, str) or not ref_raw.strip():
        raise StorageConfigError(
            "erasure.key_source.ref is required for type '1password': "
            f"{_OP_REF_SCHEME}<vault>/<item>/<field>"
        )
    ref = ref_raw.strip()
    parts = ref[len(_OP_REF_SCHEME) :].split("/") if ref.startswith(_OP_REF_SCHEME) else []
    if len(parts) != 3 or any(
        not part or any(ch.isspace() or not ch.isprintable() for ch in part) for part in parts
    ):
        raise StorageConfigError(
            f"erasure.key_source.ref must be {_OP_REF_SCHEME}<vault>/<item>/<field> with no "
            f"whitespace, got {ref_raw!r}"
        )
    return ref

