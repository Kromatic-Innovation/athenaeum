# SPDX-License-Identifier: Apache-2.0
"""Shared configuration code that every settings module builds on (tier 1).

Holds what more than one area of settings needs: the config parser and the
disk fallback loader, the default seed (``_DEFAULTS``), the removed-key and
removed-env-var tables and their finders, the cache-dir and knowledge-root
defaults, and the shared parsing helpers (``env_number``,
``_resolve_positive_int_knob``).

Layering: settings modules (``*_settings.py``) import this module; :mod:`athenaeum.config`
imports this module too, and does not offer the names of either
(athenaeum#3344): import a name from the module that defines it. Nothing here
imports :mod:`athenaeum.config`, so there is no cycle (athenaeum#3335).

A helper that two areas share lives here and keeps its name, underscore
included. The logger keeps the name ``athenaeum.config`` so a record emitted
from here is still filtered and captured under the address operators know.
"""

from __future__ import annotations

import copy
import functools
import logging
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TypeVar

import yaml

from athenaeum.storage import local

logger = logging.getLogger("athenaeum.config")

# The single source of truth for the default knowledge-directory root (issue
# athenaeum#537). This is the *tilde template* form used as the CLI ``--path`` default
# and as the fallback in resolver helpers; every consumer expands it via
# ``.expanduser()`` (directly, or through the argparse value it seeds). Keeping
# it here — rather than as 38 copies of ``Path("~/knowledge")`` scattered across
# the ``_cmd_*`` modules — means relocating the default is a one-line edit.
# ``librarian.py`` derives its own pre-expanded runtime default from this
# constant, so the ``~/knowledge`` literal lives in exactly one module.
DEFAULT_KNOWLEDGE_ROOT = Path("~/knowledge")

_T = TypeVar("_T")


def env_number(name: str, cast: Callable[[str], _T]) -> _T | None:
    """Parse env var *name* via *cast*, or ``None`` if unset **or malformed**.

    The one place numeric env overrides are read (issue athenaeum#519/#524). A ``None``
    return means "no usable env value — fall through to yaml/default"; a
    non-``None`` return is the parsed override and is **authoritative over
    yaml** (M1), including a parsed ``0``.

    On a malformed value it logs a WARNING naming the variable (M2) and returns
    ``None`` instead of silently swallowing the typo — every numeric knob
    previously resolved a mistyped ``ATHENAEUM_MAX_RUNTIME=600x``
    to its default with no signal at any level.

    This settles the malformed-value policy for numeric knobs — WARN and fall
    back — that athenaeum#528 sweeps across the remaining hand-rolled resolvers.
    """
    raw = os.environ.get(name)
    if raw is None:
        return None
    try:
        return cast(raw)
    except (TypeError, ValueError):
        logger.warning(
            "Ignoring malformed %s=%r (expected %s); falling back to yaml/default.",
            name,
            raw,
            getattr(cast, "__name__", str(cast)),
        )
        return None


# Issue athenaeum#519/#521 (H9 + L3): the single canonical default cache-dir location
# and the single resolver honouring the ``ATHENAEUM_CACHE_DIR`` override.
#
# Before this, ``~/.cache/athenaeum`` was constructed by hand at ~13 sites
# across 8 modules — some consulting the env var first, most not — so "honours
# ``ATHENAEUM_CACHE_DIR``" was a per-site property new code got wrong by
# default (H9: ``serve`` wrote/read the wrong index). Every site now routes
# through :data:`DEFAULT_CACHE_DIR` / :func:`resolve_cache_dir`; a guard test
# asserts the literal is constructed nowhere else.
DEFAULT_CACHE_DIR: Path = Path("~/.cache/athenaeum")


def resolve_cache_dir(cache_dir: Path | None = None) -> Path:
    """Resolve the athenaeum cache dir: ``arg > ATHENAEUM_CACHE_DIR env > default``.

    Returns an ``expanduser()``-ed path (``~`` expanded); callers that need a
    fully-resolved absolute path call ``.resolve()`` on the result. This is the
    one place ``~/.cache/athenaeum`` is defaulted and the env override applied.
    """
    if cache_dir is not None:
        return Path(cache_dir).expanduser()
    env = os.environ.get("ATHENAEUM_CACHE_DIR")
    if env:
        return Path(env).expanduser()
    return DEFAULT_CACHE_DIR.expanduser()


_DEFAULTS: dict[str, Any] = {
    "auto_recall": True,
    # Issue athenaeum#1825: re-pinned from "fts5" to "vector" (hybrid vector +
    # FTS5 RRF fusion, recall.hybrid default on) by operator ruling on issue
    # athenaeum#1736 -- see docs/design/native-memory-baseline.md Section 7 for
    # the measured basis. "fts5" is now the opt-out
    # (search_backend: fts5). A default install without the vector extra
    # (chromadb) degrades to fts5 with one logged warning, both at query
    # time (VectorBackend.query in athenaeum.search) and at build time
    # (librarian.reindex / _cmd_index.py's cmd_rebuild_index, issue
    # athenaeum#2592) -- reindex and session-end build a real fts5 index
    # instead of erroring, so the query-time fallback has something to read.
    "search_backend": "vector",
    "vector": {
        "provider": "chromadb",
        # Issue athenaeum#315 seam: the embedding model. Kept at the documented
        # default; incremental seeding (issue athenaeum#348) is the one-time re-embed
        # that makes evaluating a stronger model cheap. Do NOT change this
        # default without a recorded eval — swapping it forces a full
        # re-embed of the whole corpus.
        "embedding_model": "all-MiniLM-L6-v2",
        "collection": "wiki",
    },
    "recall": {
        # Extra intake roots scanned recursively alongside the wiki. Paths
        # are resolved relative to ``knowledge_root``. ``raw/auto-memory``
        # is the agent-auto-memory intake tree (per-scope agent-written
        # notes); ``raw/claude-session`` is where the ``remember`` MCP
        # tool itself writes under the stdio transport (issue
        # athenaeum#2313) -- without it, a fact saved via ``remember``
        # returned nothing from `recall` until the next compile; and
        # ``raw/remote-session`` is the same thing for a server started
        # with ``--transport http`` (issue athenaeum#2385), which must not
        # file an unknown host's writes in a directory named for Claude.
        # All three show up in recall, labelled ``[uncompiled]`` and
        # ranked below the compiled wiki, without separate plumbing.
        # Set to an empty list to restrict recall to the compiled wiki
        # only.
        "extra_intake_roots": [
            "raw/auto-memory",
            "raw/claude-session",
            "raw/remote-session",
        ],
    },
    # NOTE (issue athenaeum#231): only seed a key here when this dict is its single
    # source of truth. Keys whose defaults live next to their consumer code
    # (librarian.cluster_threshold / cluster_output, contradiction.*) must
    # NOT be seeded: load_config() would merge the seed into every config,
    # the resolver would see it as "user-set", and the module-level code
    # default — plus any future change to it — becomes unreachable. That is
    # how the athenaeum#187 resolver-cap raise (50 -> 250) was silently reverted to
    # 50 through the config path.
}


# Yaml keys that USED TO resolve to real behavior and no longer do -- a
# stale ``athenaeum.yaml`` left over from before the key's removal must not
# silently change meaning (it can't anymore: nothing reads it), and it must
# not silently look ignored either. Map each removed key to the issue that
# removed it so a stale operator config gets a loud, specific WARNING
# instead of quietly doing nothing. Mirrors the WARN-and-fall-back
# convention :func:`env_number` established for malformed values -- same
# "same typo/same stale-key, same visible outcome" goal, applied to keys
# instead of values.
#
# Each key is the FULL dotted path from the yaml root: ``section.subkey``
# for a top-level removed key (for example ``librarian.retention``,
# ``resolve.model``), or ``section.subsection.subkey`` one level deeper
# (for example ``librarian.delta.enabled``) for a removed switch that lived
# alongside other subkeys of the same subsection that are still read (for
# example ``librarian.delta.max_affected_clusters``). Originally scoped to
# ``librarian.*`` alone (hence the plain, unprefixed keys of the first few
# entries below); generalized in athenaeum#2463 to cover removed keys under
# any top-level section, since not every removed key lives under
# ``librarian``.
_REMOVED_CONFIG_KEYS: dict[str, str] = {
    "librarian.corrections.sensitive_fields": (
        "removed in athenaeum#3162; a correction is now routed by the same "
        "storage settings as every other writer, so a field kept on a separate "
        "location is named once, under `storage.routes` (a `page_type` and its "
        "`fields` sent `to` a location outside the corpus). While "
        "this key is non-empty a compile skips its correction phase (batches "
        "stay queued, nothing is applied) and ratifying a field correction is "
        "refused with the exact replacement; other commands only show this "
        "notice"
    ),
    "storage.excluded_fields": (
        "removed in athenaeum#3173; name the page type and its fields in "
        "`storage.routes` instead (`- page_type: person`, `fields: [...]`, "
        "`to: [<location>]`). The first command that reads or writes a routed "
        "field refuses to run while this key is set and prints the entries "
        "that reproduce what it did; no record moves"
    ),
    "storage.excluded_read_mapping": (
        "removed in athenaeum#3173; a `storage.routes` entry names its page "
        "type directly, so no page-type-to-class table is needed. The first "
        "command that reads or writes a routed field refuses to run while "
        "this key is set and prints the entries that reproduce what it did; "
        "no record moves"
    ),
    "serve.excluded_fields": (
        "renamed in athenaeum#3163; use `serve.sensitive_reads: on | off` "
        "(same values, same per-profile defaults) instead. `athenaeum serve` "
        "refuses to start while this key is set, because ignoring it would "
        "silently change what a served process returns"
    ),
    "serve.audience": (
        "removed in athenaeum#3305; who may read what is decided by the "
        "`access:` policy now, not by an audience pin on the server. Run "
        "`athenaeum access migrate` to turn the pin into grants, then delete "
        "this key; see docs/guides/access-migration.md"
    ),
    "librarian.writer_identity_enforced": (
        "removed in athenaeum#3305; self-declared identity never confers "
        "authority now, so there is nothing left to switch on. Delete this key "
        "(and the `ATHENAEUM_WRITER_IDENTITY_ENFORCED` env var); see "
        "docs/guides/access-migration.md"
    ),
    "librarian.authority_grant_implications": (
        "removed in athenaeum#3305; a memory's own `asserter.grants` no longer "
        "ranks one writer above another, so the map that ordered those grants "
        "is gone. Two different asserters are equal authority, and a "
        "contradiction between them is queued unless an independent third "
        "claim corroborates. Delete this key; who may act is decided by the "
        "`access:` policy, see docs/guides/access-migration.md"
    ),
}

# The release that removed each key of :data:`_REMOVED_CONFIG_KEYS`. A notice
# is compatibility code with an end date: it is deleted two MINOR releases
# after the one that removed its key (the rule is in CONTRIBUTING.md, enforced
# by ``tests/test_config_unknown_keys.py``). Keys in
# :data:`_NEVER_EXPIRING_REMOVED_CONFIG_KEYS` are exempt.
_REMOVED_CONFIG_KEY_RELEASES: dict[str, str] = {
    "librarian.corrections.sensitive_fields": "0.31.0",
    "storage.excluded_fields": "0.32.0",
    "storage.excluded_read_mapping": "0.32.0",
    "serve.excluded_fields": "0.31.0",
    "serve.audience": "0.36.0",
    "librarian.writer_identity_enforced": "0.36.0",
    "librarian.authority_grant_implications": "0.36.0",
}

# Removed keys whose notice never expires: a stale copy of each one silently
# changes who can see what, so a permanent notice (and, for the refusing
# ones, a permanent refusal) is cheaper than ignoring it.
_NEVER_EXPIRING_REMOVED_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "serve.excluded_fields",
        "storage.excluded_fields",
        "storage.excluded_read_mapping",
        "librarian.corrections.sensitive_fields",
        "serve.audience",
        "librarian.writer_identity_enforced",
        "librarian.authority_grant_implications",
    }
)

# Yaml VALUES that used to be accepted and no longer are, keyed by the dotted
# path of the key that still IS read. ``(dotted_key, value)`` -> notice.
# The value loads (unchanged) and the key's resolver falls back to its
# default, so the notice says what it is read as now.
_REMOVED_CONFIG_VALUES: dict[tuple[str, str], str] = {
    ("librarian.oversize_page_action", "split"): (
        "removed in athenaeum#3377 (the reactive split disposition was "
        "retired in athenaeum#2550); it is read as 'review', the default -- "
        "an over-threshold page is flagged `needs_split` and the merge "
        "proceeds; the unattended librarian.page_recompile pipeline "
        "(see librarian.page_recompile.mode) replaces it"
    ),
}


def find_removed_config_values(config: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Return ``(dotted_key, value, reason)`` for each removed VALUE set in *config*.

    The value-level sibling of :func:`find_removed_config_keys`. Reads
    nothing and logs nothing.
    """
    found: list[tuple[str, str, str]] = []
    for (dotted_key, value), reason in _REMOVED_CONFIG_VALUES.items():
        section, _, subkey = dotted_key.partition(".")
        section_cfg = config.get(section)
        if isinstance(section_cfg, dict) and section_cfg.get(subkey) == value:
            found.append((dotted_key, value, reason))
    return found


# Environment variables that USED TO be read and no longer are, mapped to why.
# The config-file table above cannot see them, so an operator who set one in a
# service unit or shell profile would otherwise be silently ignored. Set to
# ANY value (including empty), the variable earns one notice, the same way a
# removed yaml key does (athenaeum#3367).
_REMOVED_ENV_VARS: dict[str, str] = {
    "ATHENAEUM_COMPARATOR_ENABLED": (
        "removed in athenaeum#3367; page de-duplication (the five-verdict "
        "comparator) is now always on, whatever this was set to"
    ),
    "ATHENAEUM_SCOPE_AWARE_RECALL_ENABLED": (
        "removed in athenaeum#3742; scope-aware recall filtering is gone and "
        "recall relies on search ranking alone"
    ),
    "ATHENAEUM_AUDIENCE": (
        "removed in athenaeum#3305; who may read what is decided by the "
        "`access:` policy now, not by an audience pin. Run `athenaeum access "
        "migrate`; see docs/guides/access-migration.md"
    ),
    "ATHENAEUM_WRITER_IDENTITY_ENFORCED": (
        "removed in athenaeum#3305; self-declared identity never confers "
        "authority now, so there is nothing left to switch on; see "
        "docs/guides/access-migration.md"
    ),
    "ATHENAEUM_AUTO_APPLY_PROPOSALS_DISAGREEMENT_TRIGGER": (
        "removed in athenaeum#4376; see "
        "`librarian.auto_apply_proposals.max_overturn_rate`"
    ),
}


def find_removed_env_vars(environ: Mapping[str, str] | None = None) -> list[tuple[str, str]]:
    """Return ``(variable, reason)`` for each removed env var present in *environ*.

    *environ* defaults to ``os.environ``. Presence is the test, whatever the
    value. Reads nothing else and logs nothing.
    """
    env = os.environ if environ is None else environ
    return [(name, reason) for name, reason in _REMOVED_ENV_VARS.items() if name in env]


def format_removed_env_notice(name: str, reason: str) -> str:
    """One plain-English line naming a removed environment variable."""
    return (
        f"environment variable `{name}` is set but no longer has any effect: {reason}. "
        "Unset it."
    )


# The subset of :data:`_REMOVED_CONFIG_KEYS` whose presence makes a STAGE
# refuse (or, for the compile's correction phase, skip) rather than just be
# ignored, mapped to what each one stops. ``athenaeum doctor`` fails on these
# (a warn would read as harmless) and ``scripts/deploy-guard.sh`` blocks the
# cutover on them, so the operator learns at deploy/doctor time rather than
# from the first scheduled run (athenaeum#3460). Every key here must also be a
# key of :data:`_REMOVED_CONFIG_KEYS` (guarded by a test).
_REFUSING_REMOVED_CONFIG_KEYS: dict[str, str] = {
    "librarian.corrections.sensitive_fields": (
        "every compile skips field corrections (batches stay queued) and "
        "ratifying one is refused"
    ),
    "storage.excluded_fields": (
        "the first command that reads or writes a routed field refuses to run"
    ),
    "storage.excluded_read_mapping": (
        "the first command that reads or writes a routed field refuses to run"
    ),
    "serve.excluded_fields": "`athenaeum serve` refuses to start",
    "serve.audience": (
        "`athenaeum serve`, `run`, `ingest-answers`, `recall`, `resolve-handles` and "
        "`enumerate` refuse to run"
    ),
    "librarian.writer_identity_enforced": (
        "`athenaeum serve`, `run`, `ingest-answers`, `recall`, `resolve-handles` and "
        "`enumerate` refuse to run"
    ),
    "librarian.authority_grant_implications": (
        "`athenaeum serve`, `run`, `ingest-answers`, `recall`, `resolve-handles` and "
        "`enumerate` refuse to run"
    ),
}

#: The access-vocabulary settings :func:`removed_access_settings` refuses on
#: (athenaeum#3305): yaml keys, then environment variables. ``athenaeum access
#: migrate`` reads the old pin to write the policy and is the one command that
#: never calls it.
_REMOVED_ACCESS_YAML_KEYS: tuple[str, ...] = (
    "serve.audience",
    "librarian.writer_identity_enforced",
    "librarian.authority_grant_implications",
)
_REMOVED_ACCESS_ENV_VARS: tuple[str, ...] = (
    "ATHENAEUM_AUDIENCE",
    "ATHENAEUM_WRITER_IDENTITY_ENFORCED",
)

ACCESS_MIGRATION_GUIDE = "docs/guides/access-migration.md"


def removed_access_settings(
    config: dict[str, Any] | None, environ: Mapping[str, str] | None = None
) -> list[tuple[str, str]]:
    """``(setting, reason)`` for each removed access setting still set.

    The yaml keys ``serve.audience``, ``librarian.writer_identity_enforced`` and
    ``librarian.authority_grant_implications``, and the environment variables
    ``ATHENAEUM_AUDIENCE`` and ``ATHENAEUM_WRITER_IDENTITY_ENFORCED``. A setting
    counts as set when it is present at all, whatever its value (an empty
    ``ATHENAEUM_AUDIENCE=`` counts). Every reason names
    ``docs/guides/access-migration.md``. A command that would have honoured the
    setting refuses to run while this is non-empty
    (:func:`format_removed_access_refusal`): ignoring a stale copy would silently
    change who can see or decide what. Reads nothing and logs nothing.
    """
    found: list[tuple[str, str]] = []
    if isinstance(config, dict):
        found.extend(
            (key, reason)
            for key, reason in find_removed_config_keys(config)
            if key in _REMOVED_ACCESS_YAML_KEYS
        )
    found.extend(
        (name, reason)
        for name, reason in find_removed_env_vars(environ)
        if name in _REMOVED_ACCESS_ENV_VARS
    )
    return found


def format_removed_access_refusal(found: list[tuple[str, str]]) -> str:
    """The refusal text for :func:`removed_access_settings`: every setting, then the guide."""
    lines = [f"refusing to run: removed access setting(s) still set ({len(found)}):"]
    lines.extend(f"  - `{name}`: {reason}" for name, reason in found)
    lines.append(f"Remove them; the replacement is in {ACCESS_MIGRATION_GUIDE}.")
    return "\n".join(lines)


def find_refusing_removed_config_keys(config: dict[str, Any]) -> list[tuple[str, str]]:
    """``(dotted_key, what_it_stops)`` for each *refusing* removed key set in *config*.

    A subset of :func:`find_removed_config_keys` (same presence rule): the
    keys whose stale presence stops or pauses a stage instead of being
    ignored. Reads nothing and logs nothing.
    """
    return [
        (key, _REFUSING_REMOVED_CONFIG_KEYS[key])
        for key, _reason in find_removed_config_keys(config)
        if key in _REFUSING_REMOVED_CONFIG_KEYS
    ]


# Top-level sections of ``athenaeum.yaml`` the code reads (or that the shipped
# default config / generated configuration reference names). A top-level key
# outside this set is read by nothing, so it is almost always a typo
# ("this setting does nothing"). Top-level only: nested keys are not checked.
# ``tests/test_config_unknown_keys.py`` asserts the generated configuration
# reference and the default config stay inside this set, so it cannot rot.
KNOWN_CONFIG_SECTIONS: frozenset[str] = frozenset(
    {
        "access",
        "access_ledgers",
        "audit",
        "auto_recall",
        "contradiction",
        "decay",
        "decisions",
        "dedupe",
        "dimensions",
        "entity_resolution",
        "erasure",
        "librarian",
        "llm",
        "max_tokens",
        "models",
        "off_corpus",
        "owner",
        "person_registry",
        "pii",
        "pricing",
        "privacy",
        "push_budget",
        "push_metrics",
        "recall",
        "resolve",
        "scope",
        "screening",
        "search_backend",
        "sensitivity",
        "serve",
        "spend",
        "storage",
        "thinking",
        "triage",
        "trust_policy",
        "vector",
    }
)


def find_unknown_config_keys(config: dict[str, Any]) -> list[str]:
    """Top-level keys of *config* that are not in :data:`KNOWN_CONFIG_SECTIONS`, sorted.

    Reads nothing and logs nothing. Never raises.
    """
    if not isinstance(config, dict):
        return []
    return sorted(str(k) for k in config if k not in KNOWN_CONFIG_SECTIONS)


def find_removed_config_keys(config: dict[str, Any]) -> list[tuple[str, str]]:
    """Return ``(dotted_key, reason)`` for each removed key set in *config*.

    Single source of truth for "which removed keys did the operator still
    set": :func:`parse_config` (log warning), ``athenaeum run`` (stderr
    notice) and ``athenaeum doctor`` (WARN row) all read it, so the three
    surfaces cannot disagree. A key counts as set when it is present at all,
    whatever its value -- an explicit ``enabled: true`` is as stale as
    ``enabled: false``. Reads nothing and logs nothing.
    """
    found: list[tuple[str, str]] = []
    for removed_key, reason in _REMOVED_CONFIG_KEYS.items():
        section, _, rest = removed_key.partition(".")
        section_cfg = config.get(section)
        if not isinstance(section_cfg, dict):
            continue
        if "." in rest:
            subsection, _, subkey = rest.partition(".")
            nested_cfg = section_cfg.get(subsection)
            present = isinstance(nested_cfg, dict) and subkey in nested_cfg
        else:
            present = rest in section_cfg
        if present:
            found.append((removed_key, reason))
    return found


def removed_config_keys_in_file(knowledge_dir: Path | None = None) -> list[tuple[str, str]]:
    """:func:`find_removed_config_keys` over *knowledge_dir*'s ``athenaeum.yaml``.

    Same file resolution as ``athenaeum.storage.load_config``; a missing or unreadable file
    yields ``[]``. Logs nothing (``load_config`` already logs).
    """
    root = knowledge_dir if knowledge_dir is not None else Path.home() / "knowledge"
    try:
        text = local.read_config(root)
    except OSError:
        return []
    return find_removed_config_keys(settings_in_text(text or "")[0])


def removed_config_key_reason(key: str) -> str:
    """Why the removed key *key* (dotted) is gone and what to use instead."""
    return _REMOVED_CONFIG_KEYS[key]


def format_removed_key_notice(key: str, reason: str) -> str:
    """One plain-English line naming a removed key and what replaced it."""
    return (
        f"config key `{key}` is set but no longer has any effect: {reason}. "
        "Delete it from athenaeum.yaml."
    )


#: Why a file cannot be used, for the two cases that always stopped the command reading it.
BAD_VALUE = "a value in it cannot be read"
NEVER_DEFAULTS = frozenset({local.NOT_UTF8, BAD_VALUE})


#: Top-level sections that are a set of fields: anything else in their place would be read
#: as no settings at all (athenaeum#4552).
#: The key a message names for going on with the default settings (athenaeum#4552).
HARMLESS_SETTING = "auto_recall: true"

#: What ``storage:`` itself holds: the keys read, and the two removed ones, which are
#: refused by name elsewhere.
STORAGE_KEYS = (
    "adapters",
    "backend",
    "excluded_fields",
    "excluded_read_mapping",
    "git",
    "history",
    "intake_roots",
    "mapping",
    "pii_scan_exclude",
    "routes",
)

_SECTIONS = ("storage", "privacy", "access", "serve", "recall", "librarian", "spend", "llm")


class _UnusableText(ValueError):
    """Why a text cannot be used as settings. Raised, so that no such answer is kept."""


@functools.lru_cache(maxsize=4)
def _settings_of(text: str) -> dict[str, Any]:
    """What *text* sets, parsed once per text (athenaeum#4574). Shared by every caller:
    only :func:`settings_in_text` may have it, which gives out copies."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        raise _UnusableText(f"it is not valid YAML{where}") from None
    except Exception:  # noqa: BLE001 - a date with month 13, `!!bool text`; may hold the value
        raise _UnusableText(BAD_VALUE) from None
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _UnusableText("it is not a list of `key: value` settings")
    for key in _SECTIONS:
        if raw.get(key) is not None and not isinstance(raw[key], dict):
            raise _UnusableText(f"`{key}:` must be a set of fields")
    return raw


def settings_in_text(text: str) -> tuple[dict[str, Any], str | None]:
    """The user's own settings in *text*, and why *text* cannot be used (or ``None``).

    The caller reads the file each time and may change what it gets: only the parsing of a
    text seen before is saved."""
    try:
        return copy.deepcopy(_settings_of(text)), None
    except _UnusableText as why:
        return {}, str(why)


def parse_config(text: str | None, knowledge_dir: Path) -> dict[str, Any]:
    """:func:`parse_config_checked` without its answer on whether *text* can be used."""
    return parse_config_checked(text, knowledge_dir)[0]


def parse_config_checked(
    text: str | None, knowledge_dir: Path
) -> tuple[dict[str, Any], str | None]:
    """Parse athenaeum config *text* into the merged config dict, and say why it cannot be
    used (``None``: it can).

    *text* is the contents of *knowledge_dir*/athenaeum.yaml, or ``None`` when
    there is no readable file. Returns defaults merged with any values found in
    *text*; text that is not valid YAML, or not a mapping, yields the defaults.
    Pure: reads nothing (``athenaeum.storage.load_config`` reads the file and calls
    this). *knowledge_dir* only
    names the file in log messages.
    """
    config_path = knowledge_dir / "athenaeum.yaml"
    config: dict[str, Any] = {}
    why: str | None = None
    if text is not None:
        config, why = settings_in_text(text)

    # Merge user config over defaults (one level deep). User keys absent
    # from _DEFAULTS pass through untouched so module-level code defaults
    # (and their env > yaml > default precedence chains) stay live and
    # user-set sections like ``contradiction:`` or ``resolve:`` are not
    # dropped (issue athenaeum#231). Deep-copy the seed so callers mutating nested
    # values (e.g. ``recall.extra_intake_roots``) cannot corrupt _DEFAULTS
    # process-wide.
    result: dict[str, Any] = copy.deepcopy(_DEFAULTS)
    for key, user_val in config.items():
        default_val = result.get(key)
        if isinstance(default_val, dict) and isinstance(user_val, dict):
            result[key] = {**default_val, **user_val}
        else:
            result[key] = user_val

    for removed_key, reason in find_removed_config_keys(result):
        logger.warning(
            "Ignoring removed config key %s in %s: %s.",
            removed_key,
            config_path,
            reason,
        )

    for env_name, env_reason in find_removed_env_vars():
        logger.warning("%s", format_removed_env_notice(env_name, env_reason))

    # athenaeum#3460: a top-level key nothing reads is almost always a typo.
    # ONE warning naming them all, then carry on -- never raises. Computed
    # from the user's own keys (defaults are all known sections).
    unknown_keys = find_unknown_config_keys(config)
    if unknown_keys:
        logger.warning(
            "Ignoring unknown top-level config key(s) %s in %s: no section by "
            "that name is read, so these settings do nothing (typo?). Run "
            "`athenaeum doctor` for details.",
            ", ".join(unknown_keys),
            config_path,
        )

    for dotted_key, value, reason in find_removed_config_values(result):
        logger.warning(
            "Ignoring removed config value %s: %s in %s: %s.",
            dotted_key,
            value,
            config_path,
            reason,
        )

    return result, why


class UnusableConfig(dict[str, Any]):
    """The defaults standing in for an ``athenaeum.yaml`` that could not be used.

    A store opened with it reads and never writes: the real settings may route or hold
    what the defaults would not.
    """

    reason: str = ""


def refusal_text(knowledge_dir: Path | str, why: str | None) -> str | None:
    """The one sentence every refusal over an unusable ``athenaeum.yaml`` opens with."""
    path = Path(knowledge_dir) / "athenaeum.yaml"
    return None if why is None else f"{path} cannot be used: {why}"


def config_or_stand_in(
    knowledge_dir: Path, config: dict[str, Any], why: str | None
) -> dict[str, Any]:
    """*config*, or the defaults marked as an :class:`UnusableConfig`, with a warning, when
    *why* says the file it was read from cannot be used.

    *why* comes from the same read as *config* (``athenaeum.storage.local.read_config_checked``,
    :func:`parse_config_checked`), never from a second look at the file: one saved in
    between would pass the defaults off as its settings. Raises :class:`ConfigFileError`
    for a file that no command goes on without (:data:`NEVER_DEFAULTS`).
    """
    problem = refusal_text(knowledge_dir, why)
    if problem is None:
        return config
    if why in NEVER_DEFAULTS:
        raise ConfigFileError(problem)
    logger.warning(
        "%s; the default settings are used, and nothing is written to the store or "
        "committed until it is fixed",
        problem,
    )
    stand_in = UnusableConfig(config)
    stand_in.reason = problem
    return stand_in


def _load_config_from_disk(knowledge_dir: Path | None = None) -> dict[str, Any]:
    """Read *knowledge_dir*'s ``athenaeum.yaml`` and :func:`parse_config` it.

    The in-module fallback for the resolvers below that take an optional
    pre-loaded config: this module cannot import ``athenaeum.storage``, so it
    keeps its own copy of the two-step read. Same result as
    ``athenaeum.storage.load_config``, for a file that cannot be used too.
    """
    root = knowledge_dir if knowledge_dir is not None else Path.home() / "knowledge"
    text, unread = local.read_config_checked(root)
    config, why = parse_config_checked(text, root)
    return config_or_stand_in(root, config, unread or why)


def _resolve_positive_int_knob(
    config: dict[str, Any] | None,
    key: str,
    env_var: str,
    default: int,
) -> int:
    """Resolve a positive-int ``librarian.<key>`` knob (env > yaml > default).

    Shared helper for the wiki page-size guardrails (issue athenaeum#310). Mirrors
    :func:`athenaeum.clusters.resolve_rotation_retention`'s precedence and
    coercion contract: the ``env_var`` wins when it parses to a positive int,
    otherwise the yaml key is read, otherwise *default*. ``bool`` (an ``int``
    subclass) and non-int / ``<= 0`` values fall through so ``page_warn_bytes:
    yes`` cannot become ``1`` and a nonsensical zero/negative byte count cannot
    silently disable the guardrail. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    # Issue athenaeum#524 (M2): malformed env values now WARN (via env_number) instead
    # of silently falling through. The `> 0` rejection is deliberate and kept
    # (a zero/negative byte count must not disable the guardrail), so 0 is NOT
    # authoritative here — unlike the disable-semantics knobs (M1).
    value = env_number(env_var, int)
    if value is not None and value > 0:
        return value

    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get(key)
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = int(raw)
                except (TypeError, ValueError):
                    value = None
                if value is not None and value > 0:
                    return value
    return default


def _find_top_level_block(lines: list[str], key: str) -> tuple[int, int] | None:
    """Locate an UNCOMMENTED top-level (column-0) ``key:`` block's line span.

    Returns ``(start, end)`` as a half-open ``[start, end)`` range over
    *lines* (0-indexed), where ``start`` is the ``key:`` line itself and
    ``end`` is one past the LAST line that is genuinely part of the block
    (an indented continuation, or a column-0 ``- `` list item). Returns
    ``None`` when no live (non-commented) ``key:`` line exists at column 0
    — a commented-out example block (``# dimensions:``) does not count as a
    match.

    Deliberately does NOT extend ``end`` through a trailing blank line or
    comment that follows the block's last real content line: a blank/
    comment run between the block and the next top-level key (or between
    the block and EOF) is NOT part of the block's own span and must be
    preserved untouched by a caller that replaces ``[start, end)`` — see
    :func:`athenaeum.dimension_admin.write_dimensions_config`'s own "every comment elsewhere in the
    file is left byte-identical" contract. The scan still has to look PAST
    blank/comment lines (not stop at the first one) because a comment line
    can legitimately sit BETWEEN two list items; it just never counts one
    as the new ``end`` unless real content follows it.
    """
    pattern = f"{key}:"
    start = None
    for idx, line in enumerate(lines):
        if line.startswith(pattern) and (len(line) == len(pattern) or line[len(pattern)] in " \n"):
            start = idx
            break
    if start is None:
        return None
    last_content = start
    idx = start + 1
    while idx < len(lines):
        line = lines[idx]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        if line[0].isspace() or line.startswith("-"):
            last_content = idx
            idx += 1
            continue
        break
    return start, last_content + 1


def _resolve_sample_rate(
    config: dict[str, Any] | None, *, env_var: str, key: str, default: float
) -> float:
    """Resolve a bounded [0.0, 1.0] sampling rate (env > yaml > default).

    Shared by the tier-audit sampler knobs (athenaeum#438). Out-of-range values are
    clamped into ``[0.0, 1.0]`` (a rate above 1 samples everything, below 0
    nothing); ``bool`` / non-numeric values fall through to *default*. No seed
    in ``_DEFAULTS`` (athenaeum#231) — the sampler is ON by default, so *default* is a
    real non-zero rate the resolver owns, not a disabled floor.
    """

    def _clamp(value: float) -> float:
        return max(0.0, min(1.0, value))

    # Issue athenaeum#528: malformed env now WARNs + falls back (was silent fall-through).
    value = env_number(env_var, float)
    if value is not None:
        return _clamp(value)
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get(key)
            if raw is not None and not isinstance(raw, bool):
                try:
                    return _clamp(float(raw))
                except (TypeError, ValueError):
                    pass
    return default


def _resolve_optional_positive_number(
    config: dict[str, Any] | None,
    block: str,
    key: str,
    env_var: str,
    *,
    cast: type,
) -> Any | None:
    """Resolve an OPTIONAL positive number ``<block>.<key>`` (env > yaml > None).

    Shared helper for the spend ceilings (issue athenaeum#378). Unlike
    :func:`_resolve_positive_int_knob`, an unset knob resolves to ``None`` — a
    ceiling is off unless the operator opts in — rather than a code default.
    ``env_var`` wins when it parses to a positive number, otherwise the yaml key
    is read, otherwise ``None``. ``bool`` (an ``int`` subclass) and non-numeric
    / ``<= 0`` values fall through to ``None`` so ``max_usd_per_day: yes`` cannot
    become ``1`` and a nonsensical zero/negative ceiling cannot silently pin the
    pass to a no-op. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    # Issue athenaeum#524 (M2): malformed env values now WARN (via env_number) instead
    # of silently falling through. The `> 0` rejection is deliberate and kept
    # (a zero/negative ceiling must not silently pin the pass to a no-op), so 0
    # is NOT authoritative here — unlike the disable-semantics knobs (M1).
    value = env_number(env_var, cast)
    if value is not None and value > 0:
        return value

    if isinstance(config, dict):
        cfg = config.get(block)
        if isinstance(cfg, dict):
            raw = cfg.get(key)
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = cast(raw)
                except (TypeError, ValueError):
                    value = None
                if value is not None and value > 0:
                    return value
    return None


def _structured_upsert_str_list(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    out: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip() and item.strip() not in out:
            out.append(item.strip())
    return tuple(out)


class StorageConfigError(ValueError):
    """Raised when the storage layer is misconfigured.

    Loud by design (mirrors :class:`athenaeum.provider.ProviderConfigError`):
    a mapping that names an adapter that does not exist, or a custom adapter
    definition with a malformed policy, must never silently fall back to the
    default surface — that would route a class the operator meant to *exclude*
    straight into the recalled corpus. Defined here (and re-exported by
    :mod:`athenaeum.storage`) so the config resolvers can raise it without
    importing the storage layer.
    """


class ConfigFileError(StorageConfigError):
    """An ``athenaeum.yaml`` that is there but cannot be used (``athenaeum.storage.config_file``).

    Raised by a run, a commit and a write to the store: going on with the defaults would
    turn off every rule in the file.
    """
