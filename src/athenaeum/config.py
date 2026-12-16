# SPDX-License-Identifier: Apache-2.0
"""Athenaeum configuration resolution layer — L2.

Contract: this module is THE resolution layer for every operator-facing
knob in athenaeum (~50 ``resolve_*`` functions and counting) — not just
"sidecar behavior" as an early version of this docstring undersold it.
Every knob, without exception, resolves through the SAME precedence rule:
**env var > ``athenaeum.yaml`` > code default.** ``athenaeum.storage.load_config``
reads ``athenaeum.yaml`` from the knowledge directory root and :func:`parse_config`
merges it over the defaults; each ``resolve_*``
function then layers the env override and the default on top of whatever
``load_config`` returned (or on ``None``, for callers that skip disk
entirely). Missing config, missing keys, and a missing file all fall back
to sensible defaults rather than raising — the small set of deliberate
fail-loud exceptions is documented below.

FACTORING RULE (durable — enforce on every new knob): **a new knob is not
done until it is added here as a ``resolve_*`` function AND documented in
``docs/reference/configuration.md``.** This module is the only place precedence is
implemented; do not hand-roll env/yaml lookups in another module, and do
not let a knob land without its docs entry — the resolver function and the
docs page are two halves of one change.

Layering (L2): sits above L1 (models/schemas/provenance/registry/
authority/storage) and L0 primitives, and below L3 (search/pii/
fingerprint/...) and everything above. May import L0/L1 freely. It must
NOT import L3+ at module level — screening is L3 and screening does not
depend on config at import time — but ``resolve_screening`` (~line 1414)
does a FUNCTION-LOCAL ``from athenaeum.screening import (...)`` purely to
reuse validation constants/exception types (``_ACCESS_RANK``,
``VALID_MEDICAL_ACTIONS``, ``ScreeningConfigError``) so this module doesn't
duplicate them. That import is a deliberate, one-way "reach up" confined
to a single function body — it is not a real import cycle (screening never
imports config back) and must stay deferred so `import athenaeum.config`
itself never pulls in L3.

Malformed-env-value policy (issue athenaeum#519/#528)
--------------------------------------------
Every numeric env override (``ATHENAEUM_*``) is read through
:func:`_env_number`, which enforces ONE policy for a value that fails to
parse: **log a WARNING naming the variable, then fall back** to yaml/default.
This replaces four incompatible hand-rolled behaviours that used to depend on
which knob you mistyped — silent fall-through, silent return-default, a silent
hard-zero, and a hard crash — so the same typo now produces the same,
predictable, *visible* outcome everywhere.

The one deliberate exception is a small, enumerated set of **fail-loud** knobs
that raise :class:`ValueError` on a bad value BY DESIGN, because silently
falling back would hide an operator error with a safety cost:
``ATHENAEUM_RESOLVE_AUTO_APPLY_THRESHOLD`` (and its per-action siblings, in
:mod:`athenaeum.resolutions`) and ``ATHENAEUM_SCREEN_MEDICAL``. These are the
documented exceptions to the WARN-and-fall-back rule, not accidental
divergence. Separately, out-of-*range* validation (e.g. a ``[0.0, 1.0]``
bound, or a ``> 0`` guardrail) is a per-knob concern layered on top of the
shared parse and is unaffected by this policy.
"""

from __future__ import annotations

import base64
import copy
import errno
import importlib.util
import logging
import math
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from athenaeum.env_flags import env_bool
from athenaeum.models import default_model_rates, model_has_price
from athenaeum.storage import local

logger = logging.getLogger(__name__)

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


def _env_number(name: str, cast: Callable[[str], _T]) -> _T | None:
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
# convention :func:`_env_number` established for malformed values -- same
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
    "librarian.scope_aware_recall_enabled": (
        "removed in athenaeum#3742; scope-aware recall filtering is gone and "
        "recall relies on search ranking alone, so this key (and its "
        "`ATHENAEUM_SCOPE_AWARE_RECALL_ENABLED` env var) is no longer read "
        "and has no effect"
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
    "librarian.scope_aware_recall_enabled": "0.34.0",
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
        "`athenaeum serve`, `athenaeum run` and `athenaeum ingest-answers` refuse to run"
    ),
    "librarian.writer_identity_enforced": (
        "`athenaeum serve`, `athenaeum run` and `athenaeum ingest-answers` refuse to run"
    ),
    "librarian.authority_grant_implications": (
        "`athenaeum serve`, `athenaeum run` and `athenaeum ingest-answers` refuse to run"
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
        raw = yaml.safe_load(text) if text is not None else None
    except (yaml.YAMLError, OSError):
        return []
    return find_removed_config_keys(raw) if isinstance(raw, dict) else []


def format_removed_key_notice(key: str, reason: str) -> str:
    """One plain-English line naming a removed key and what replaced it."""
    return (
        f"config key `{key}` is set but no longer has any effect: {reason}. "
        "Delete it from athenaeum.yaml."
    )


def parse_config(text: str | None, knowledge_dir: Path) -> dict[str, Any]:
    """Parse athenaeum config *text* into the merged config dict.

    *text* is the contents of *knowledge_dir*/athenaeum.yaml, or ``None`` when
    there is no readable file. Returns defaults merged with any values found in
    *text*; text that is not valid YAML, or not a mapping, yields the defaults.
    Pure: reads nothing (``athenaeum.storage.load_config`` reads the file and
    calls this). *knowledge_dir* only names the file in log messages.
    """
    config_path = knowledge_dir / "athenaeum.yaml"
    config: dict[str, Any] = {}

    if text is not None:
        try:
            raw = yaml.safe_load(text)
            if isinstance(raw, dict):
                config = raw
        except yaml.YAMLError:
            pass  # fall back to defaults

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

    return result


def _load_config_from_disk(knowledge_dir: Path | None = None) -> dict[str, Any]:
    """Read *knowledge_dir*'s ``athenaeum.yaml`` and :func:`parse_config` it.

    The in-module fallback for the resolvers below that take an optional
    pre-loaded config: this module cannot import ``athenaeum.storage``, so it
    keeps its own copy of the two-step read. Same result as
    ``athenaeum.storage.load_config``.
    """
    root = knowledge_dir if knowledge_dir is not None else Path.home() / "knowledge"
    text: str | None = None
    try:
        text = local.read_config(root)
    except OSError:
        pass  # unreadable, or not a file: fall back to defaults
    return parse_config(text, root)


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


def resolve_relay_local_prefixes(config: dict[str, Any] | None) -> frozenset[str]:
    """Operator-extended local-part relay/notification prefixes (issue athenaeum#2210).

    Read from ``librarian.attribution.relay_local_prefixes``. Layered onto
    :data:`athenaeum.pii_attribution.BUILTIN_RELAY_LOCAL_PREFIXES` by
    :func:`athenaeum.pii_attribution.build_attribution_context` — this
    resolver returns only the operator's additions, matching every other
    ``resolve_*`` knob's DEFAULT-EMPTY convention (issue athenaeum#231); the
    built-in set is this module's business to merge, not config's.

    Deliberately NOT delegated through a shared per-key helper (unlike most
    of this module's other list-valued resolvers): this function, and its
    two siblings below, each inline the full ``librarian`` ->
    ``attribution`` -> ``<key>`` chain so
    ``tests/test_config_resolver_parity_generic.py`` — which discovers a
    resolver's yaml nesting by scanning ITS OWN source for string literals
    in outer-to-inner order — finds all three literals in the right order.
    A shared helper taking the leaf key as a parameter would discover that
    leaf-key literal at the CALL SITE, ahead of "librarian"/"attribution"
    found inside the helper, which is backwards for this nesting.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("relay_local_prefixes")
                if isinstance(raw, list):
                    return frozenset(
                        s.strip().lower() for s in raw if isinstance(s, str) and s.strip()
                    )
    return frozenset()


def resolve_operator_mailer_domains(config: dict[str, Any] | None) -> frozenset[str]:
    """The operator's mailer domains for D1-narrow (issue athenaeum#2210).

    Read from ``librarian.attribution.operator_mailer_domains``. An address
    at one of these domains, on a page that is not the configured owner's
    own, is a non-personal identifier enforced from day one (design
    ``docs/design/attribution-verification.md`` §5.1, D1-narrow). DEFAULT-
    EMPTY: unconfigured, this check never fires. See
    :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian.attribution.*`` chain rather than sharing a helper.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("operator_mailer_domains")
                if isinstance(raw, list):
                    return frozenset(
                        s.strip().lower() for s in raw if isinstance(s, str) and s.strip()
                    )
    return frozenset()


def resolve_relay_domains(config: dict[str, Any] | None) -> frozenset[str]:
    """Whole-domain relay entries for D1-domain (issue athenaeum#2210).

    Read from ``librarian.attribution.relay_domains``. Logged as
    ``non-personal`` but OBSERVE-ONLY (design §5.1, D1-domain) — a
    whole-domain entry over-denies that domain's real employees, so unlike
    :func:`resolve_relay_local_prefixes`
    and :func:`resolve_operator_mailer_domains` this set is never enforced in
    this issue. DEFAULT-EMPTY: unconfigured, this check never fires. See
    :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian.attribution.*`` chain rather than sharing a helper.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("relay_domains")
                if isinstance(raw, list):
                    return frozenset(
                        s.strip().lower() for s in raw if isinstance(s, str) and s.strip()
                    )
    return frozenset()


#: Default for :func:`resolve_attribution_accuracy_floor` (issue athenaeum#2211,
#: design §12.3): the Wilson-lower-bound accuracy a question class's held-out
#: split must clear, at or above its calibrated threshold, to recommend a
#: tier at all. One floor for every outcome -- confirming a value as the
#: target's own and re-attributing it to someone else are held to the same
#: bar (design §17, decision 2).
DEFAULT_ATTRIBUTION_ACCURACY_FLOOR = 0.95


def resolve_attribution_accuracy_floor(config: dict[str, Any] | None) -> float:
    """Resolve the contact-attribution calibration's accuracy floor (athenaeum#2211).

    Read from ``librarian.attribution.accuracy_floor``. DEFAULT 0.95 (design
    §12.3). Env ``ATHENAEUM_ATTRIBUTION_ACCURACY_FLOOR`` > yaml
    ``librarian.attribution.accuracy_floor`` > this default. A parsed env
    value is authoritative over yaml (mirroring
    :func:`resolve_min_merge_confidence`'s M1 precedent); a malformed env
    value logs a WARNING (via :func:`_env_number`) and falls back to yaml. A
    ``bool``/non-numeric/out-of-``[0, 1]`` yaml value falls through to the
    default — an accuracy floor outside ``[0, 1]`` is never a usable bar.
    """
    value = _env_number("ATHENAEUM_ATTRIBUTION_ACCURACY_FLOOR", float)
    if value is not None:
        if 0.0 <= value <= 1.0:
            return value
        logger.warning(
            "Ignoring out-of-range ATHENAEUM_ATTRIBUTION_ACCURACY_FLOOR=%r "
            "(expected a value in [0, 1]); falling back to yaml/default.",
            value,
        )
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("accuracy_floor")
                if raw is not None and not isinstance(raw, bool):
                    try:
                        parsed = float(raw)
                    except (TypeError, ValueError):
                        return DEFAULT_ATTRIBUTION_ACCURACY_FLOOR
                    if 0.0 <= parsed <= 1.0:
                        return parsed
    return DEFAULT_ATTRIBUTION_ACCURACY_FLOOR


def resolve_attribution_context_labels(config: dict[str, Any] | None) -> frozenset[str]:
    """Operator-extended C3 attribution-label phrases (issue athenaeum#2215).

    Read from ``librarian.attribution.context_labels``. Layered onto
    :data:`athenaeum.pii_attribution.BUILTIN_CONTEXT_LABELS` by
    :func:`athenaeum.pii_attribution.build_attribution_context` -- this
    resolver returns only the operator's additions, matching every other
    ``resolve_*`` knob's DEFAULT-EMPTY convention (issue athenaeum#231); the
    built-in list is that module's business to merge, not config's. See
    :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian.attribution.*`` chain rather than sharing a helper.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("context_labels")
                if isinstance(raw, list):
                    return frozenset(
                        s.strip().lower() for s in raw if isinstance(s, str) and s.strip()
                    )
    return frozenset()


def resolve_attribution_context_window_chars(config: dict[str, Any] | None) -> int:
    """C3's source-context proximity window, in characters each side of a
    value occurrence (issue athenaeum#2215).

    Read from ``librarian.attribution.context_window_chars``. Design
    ``docs/design/attribution-verification.md`` §5.1 (C3) calls for "a short
    window" around a value's occurrence in its cited source but states no
    number -- tuning the figure against a real store is explicitly out of
    scope for this issue (the issue's own "Out of scope" section: deployment
    calibration is operator-side). ``200`` is this issue's chosen starting
    default: wide enough to catch a same-paragraph "Referred by ..." / "cc
    ..." line near a signature block, narrow enough to stay a SHORT window
    rather than scanning the whole source. An operator who finds it too wide
    or too narrow for their store tunes it here with no code change. See
    :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian.attribution.*`` chain rather than sharing a helper (the
    nested path also rules out :func:`_resolve_positive_int_knob`, which only
    reads one level, ``librarian.<key>``).

    Malformed (non-int, bool, or ``<= 0``) yaml values fall through to the
    default rather than silently disabling or widening the window
    unexpectedly.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("context_window_chars")
                if raw is not None and not isinstance(raw, bool):
                    try:
                        value = int(raw)
                    except (TypeError, ValueError):
                        value = None
                    if value is not None and value > 0:
                        return value
    return 200


def resolve_attribution_thresholds(config: dict[str, Any] | None) -> dict[str, float]:
    """Per-question-class calibrated-probability thresholds (issue athenaeum#2212).

    Read from ``librarian.attribution.thresholds``, a mapping of question
    class to the CALIBRATED probability an escalation must reach before its
    placement is filed (design ``docs/design/attribution-verification.md``
    §8.2: "A deployment can override them in
    ``librarian.attribution.thresholds.<class>``. A threshold is a calibrated
    probability, not a raw score"). DEFAULT-EMPTY: unconfigured, every class
    falls back to the shipped calibration record's own threshold
    (:func:`athenaeum.pii_attribution.threshold_for_class`).

    SINGLE-ARGUMENT by design: this returns the WHOLE mapping and the caller
    selects its class, rather than taking a class parameter. A two-argument
    ``resolve_*`` cannot be exercised by
    ``tests/test_config_resolver_parity_generic.py``'s prober (which only
    ever calls ``fn(config)``) and would have to be excluded from it.

    Keys are NOT filtered against the question-class vocabulary: an unknown
    key is simply never looked up by the one caller, so dropping it here
    would buy nothing and would hide a typo behind a silent empty result
    instead of leaving it visible in the returned mapping. VALUES are
    validated: a non-numeric value, a ``bool`` (``int`` subclass guard), or
    one outside ``[0, 1]`` is logged at WARNING and omitted rather than
    raising — a malformed threshold must not take a run down, and omitting it
    falls back to the calibration record, which is the safe direction (design
    §8.1 sends an item with no valid threshold to a human).

    See :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian`` -> ``attribution`` -> ``thresholds`` chain rather than
    sharing a helper.
    """
    resolved: dict[str, float] = {}
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("thresholds")
                if isinstance(raw, dict):
                    for key, value in raw.items():
                        name = str(key).strip()
                        if not name:
                            continue
                        if isinstance(value, bool) or not isinstance(value, (int, float)):
                            logger.warning(
                                "Ignoring non-numeric attribution threshold for "
                                "question class %r: %r",
                                name,
                                value,
                            )
                            continue
                        parsed = float(value)
                        if not 0.0 <= parsed <= 1.0:
                            logger.warning(
                                "Ignoring out-of-range attribution threshold for "
                                "question class %r: %r (expected a calibrated "
                                "probability in [0, 1])",
                                name,
                                parsed,
                            )
                            continue
                        resolved[name] = parsed
    return resolved


def resolve_attribution_escalate(config: dict[str, Any] | None) -> bool:
    """``librarian.attribution.escalate`` (default False). DEFAULT OFF.

    Issue athenaeum#2212: gates the librarian's shadow-escalation phase
    (``librarian._run_attribution_shadow_phase``), which escalates already-
    parked SHADOW attribution suspects to the measured tier and logs the
    placement it would have made. With this off (the default), that phase
    returns immediately — no client constructed, no suspect directory read,
    no model call, and no change to any writer's output.

    DEFAULT OFF is deliberate, for the same reason
    :func:`resolve_rule_proposals_enabled` is: this wiring adds a NEW
    unattended model call to the nightly run. It is also the design's own
    staging (§9.1): until the mode knob lands, "the code observes", and an
    operator opts into even the observe-mode model spend.

    Mirrors :func:`resolve_rule_proposals_enabled`'s shape: env
    ``ATHENAEUM_ATTRIBUTION_ESCALATE`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.attribution.escalate`` > default
    ``False``. Non-bool yaml values and unrecognized env strings log a warning and fall through to
    the next source.
    """
    env_value = env_bool("ATHENAEUM_ATTRIBUTION_ESCALATE", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("escalate")
                if isinstance(raw, bool):
                    return raw
    return False


#: Default for :func:`resolve_attribution_max_escalations_per_run` (issue
#: athenaeum#2212): how many parked shadow suspects one run may escalate.
#: There is no pre-existing per-run cap this phase could reuse — the
#: librarian's ``max_api_calls`` is a run-wide ceiling the entity tier has
#: usually already spent by the time this phase runs, so it bounds nothing
#: here. 25 is chosen as the design's own cost unit: §13 prices one
#: escalation at roughly 250 output tokens, so a capped run adds a small,
#: predictable, bounded increment rather than a cost proportional to however
#: many suspects a backlog happens to hold.
DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN = 25


def resolve_attribution_max_escalations_per_run(config: dict[str, Any] | None) -> int:
    """``librarian.attribution.max_escalations_per_run`` (default 25).

    Issue athenaeum#2212: caps how many parked SHADOW suspects the
    librarian's shadow-escalation phase escalates in one run, so a store
    with a large parked backlog pays a bounded increment per run instead of
    one model call per suspect. ``<= 0`` disables the phase entirely (the
    same "a non-positive value means off" escape hatch
    :func:`athenaeum.librarian.librarian_max_runtime` uses for its own
    deadline).

    Env ``ATHENAEUM_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN`` > yaml
    ``librarian.attribution.max_escalations_per_run`` >
    :data:`DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN`. A malformed env
    value logs a WARNING (via :func:`_env_number`) and falls back to yaml; a
    ``bool`` or non-integer yaml value falls through to the default. See
    :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian.attribution.*`` chain rather than sharing a helper.
    """
    value = _env_number("ATHENAEUM_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN", int)
    if value is not None:
        return value
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            attribution_cfg = librarian_cfg.get("attribution")
            if isinstance(attribution_cfg, dict):
                raw = attribution_cfg.get("max_escalations_per_run")
                if raw is not None and not isinstance(raw, bool):
                    try:
                        return int(raw)
                    except (TypeError, ValueError):
                        return DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN
    return DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN


class AttributionModeConfigError(ValueError):
    """Raised by :func:`resolve_attribution_mode` on an unknown mode.

    Mirrors :class:`PiiHazardClassifierConfigError` /
    :class:`SensitivityRoutingConfigError` / ``ScreeningConfigError`` /
    ``StorageConfigError``: a misrouted knob must be unconfigurable, not
    silently broken (issue athenaeum#2220).
    """


#: Mode vocabulary :func:`resolve_attribution_mode` resolves to (issue
#: athenaeum#2220, design §9.1). Any value outside this tuple raises
#: :class:`AttributionModeConfigError` naming the key.
_ATTRIBUTION_VALID_MODES = ("observe", "enforce", "auto")

#: Default for :func:`resolve_attribution_mode` (issue athenaeum#2220, design
#: §9.1): ``"auto"`` is the shipped default once this issue lands. A fresh
#: install (no valid calibration record, no acknowledged observe report)
#: therefore still OBSERVES every question class -- ``auto`` only enforces a
#: class once both of decision 1's measurements exist for it.
DEFAULT_ATTRIBUTION_MODE = "auto"


def resolve_attribution_mode(config: dict[str, Any] | None) -> str:
    """``librarian.attribution.mode`` (env ``ATHENAEUM_ATTRIBUTION_MODE``,
    default ``"auto"``).

    Issue athenaeum#2220 (design §9.1): governs how a contact-value writer
    acts on :func:`athenaeum.pii_attribution.check_contact_attribution`'s
    verdict, per question class:

    - ``"observe"`` -- every writer logs the verdict and behaves exactly as
      it does today. Suspects are parked as shadow entries.
    - ``"enforce"`` -- a ``suspect`` value is parked and not written to its
      target; a ``non-personal`` value is not written to its target;
      escalation places what it can and sends the rest to the human queue.
    - ``"auto"`` (the default) -- enforces a question class only when BOTH
      hold (design §17, decision 1): a valid calibration record exists for
      the model and prompt that class resolves to, AND the operator has
      acknowledged a clean observe report for this deployment covering that
      class under the same model and prompt sha. Otherwise that class
      observes. A fresh install therefore observes every class.

    An unrecognized value raises :class:`AttributionModeConfigError` naming
    the key -- env beats yaml beats default, mirroring
    :func:`resolve_pii_hazard_classifier_mode`. See
    :func:`resolve_relay_local_prefixes` for why this inlines its own
    ``librarian.attribution.*`` chain rather than sharing a helper.
    """
    env = os.environ.get("ATHENAEUM_ATTRIBUTION_MODE")
    if env is not None and env.strip():
        mode = env.strip().lower()
        source = "env ATHENAEUM_ATTRIBUTION_MODE"
    else:
        mode = DEFAULT_ATTRIBUTION_MODE
        source = "default"
        if isinstance(config, dict):
            librarian_cfg = config.get("librarian")
            if isinstance(librarian_cfg, dict):
                attribution_cfg = librarian_cfg.get("attribution")
                if isinstance(attribution_cfg, dict):
                    raw_mode = attribution_cfg.get("mode")
                    if isinstance(raw_mode, str) and raw_mode.strip():
                        mode = raw_mode.strip().lower()
                        source = "yaml librarian.attribution.mode"
    if mode not in _ATTRIBUTION_VALID_MODES:
        raise AttributionModeConfigError(
            f"unknown librarian.attribution.mode {mode!r} (from {source}); "
            f"valid values are: {', '.join(_ATTRIBUTION_VALID_MODES)}"
        )
    return mode


def _normalize_audience_roles(values: Any) -> set[str]:
    """Case-fold, trim, and drop empties from an iterable of role ids (athenaeum#312)."""
    if not isinstance(values, (list, tuple, set)):
        return set()
    return {v.strip().lower() for v in values if isinstance(v, str) and v.strip()}


def _configured_audience_roles(
    config: dict[str, Any] | None,
    cli_value: str | None,
    section: str,
    key: str,
) -> set[str] | None:
    """Return the normalized audience roles from the first tier that sets one.

    CLI > env > yaml. ``None`` means no tier set the key at all; an empty set
    means a tier set it blank (athenaeum#312).
    """
    if cli_value is not None:
        return _normalize_audience_roles(cli_value.split(","))

    env = os.environ.get("ATHENAEUM_AUDIENCE")
    if env is not None:
        return _normalize_audience_roles(env.split(","))

    if isinstance(config, dict):
        section_cfg = config.get(section)
        if isinstance(section_cfg, dict):
            raw = section_cfg.get(key)
            if isinstance(raw, str):
                return _normalize_audience_roles(raw.split(","))
            return _normalize_audience_roles(raw)
    return None


def resolve_audience(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> set[str] | None:
    """Resolve the serve-time read-scope audience pin (issue athenaeum#312).

    Returns the role set this ``serve`` / ``recall`` process is pinned to, or
    ``None`` for the owner / default caller (FULL access — every page,
    untagged included). ``None`` keeps existing single-user installs unchanged.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` — the ``--audience`` flag's comma-separated value.
    - ``ATHENAEUM_AUDIENCE`` — comma-separated env var.
    - ``serve.audience`` — a yaml list (or comma string).
    - ``None`` — owner, unfiltered.

    An explicitly EMPTY value at any tier (blank flag, ``ATHENAEUM_AUDIENCE=``,
    empty yaml list) resolves to ``None`` = owner: to RESTRICT a caller you must
    name at least one non-empty role. Role ids are opaque, case-folded, and
    whitespace-trimmed; athenaeum assigns them no meaning (they map onto the
    operator's external RBAC). No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    return _configured_audience_roles(config, cli_value, "serve", "audience") or None


def resolve_audience_choice(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str:
    """Classify the configured audience as ``unset``, ``owner`` or ``roles`` (athenaeum#2604).

    Same tiers as :func:`resolve_audience` (CLI > env > ``serve.audience``):

    - ``"unset"`` -- nothing configured, or only blank values.
    - ``"owner"`` -- the value is exactly ``owner`` (case-folded, the SOLE
      role): a deliberate choice to serve every page.
    - ``"roles"`` -- one or more role ids.

    ``resolve_audience`` keeps its contract for its other callers; only
    ``serve --transport http --profile remote`` reads the distinction, to
    refuse "unset" and to treat ``owner`` as full access.
    """
    roles = _configured_audience_roles(config, cli_value, "serve", "audience")
    if not roles:
        return "unset"
    if roles == {"owner"}:
        return "owner"
    return "roles"


def resolve_google_contact_keys(config: dict[str, Any] | None) -> list[str]:
    """Resolve extra Google-contact dedup join-key field-names (issue athenaeum#269).

    The dedupe merge always treats the generic ``google_contact`` frontmatter
    field as a join/merge key. Some operators carry the same Google contact id
    under additional namespace-specific field names (e.g. a separate field per
    Google Workspace account). Those EXTRA field names are operator-specific
    and must never be hardcoded in shipped source -- they come entirely from
    ``athenaeum.yaml``::

        dedupe:
          google_contact_keys:
            - google_contact_<namespace>

    Returns the configured list of extra field names (the base
    ``google_contact`` key is implicit and not included here). Returns an
    empty list when unset -- a fresh install dedups on the generic
    ``google_contact`` key only, with no personal namespace literal in source.
    No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if not isinstance(config, dict):
        return []
    section = config.get("dedupe")
    if not isinstance(section, dict):
        return []
    raw = section.get("google_contact_keys")
    if not isinstance(raw, list):
        return []
    return [k.strip() for k in raw if isinstance(k, str) and k.strip()]


def resolve_retire(config: dict[str, Any] | None) -> bool:
    """Resolve the move-then-retire opt-out from yaml ``librarian.retire`` (athenaeum#259).

    The move-then-retire pass (issue athenaeum#261) moves non-contradictory raw
    auto-memory into the wiki and ``git rm``s it. It is DEFAULT-ON
    (owner-confirmed): only ``librarian.retire: false`` in ``athenaeum.yaml``
    turns it off, and the ``athenaeum run --no-retire`` CLI flag overrides to
    off at the call site. No seed in ``_DEFAULTS`` (issue athenaeum#231) — the default
    lives here in code so it stays reachable. Non-bool yaml values fall through
    to the default (on).

    This is a deliberate, kept-configurable default, not a candidate for
    removal: an operator debugging what the compile pass just wrote, or who
    is not yet confident in a fresh wiki and wants every compiled page's raw
    source to stay inspectable in the intake queue, sets this ``false`` to
    keep raw auto-memory around after it is compiled (nothing is moved into
    the wiki or ``git rm``'d). See
    [the upgrading guide's "I want to turn move-then-retire off"](../guides/upgrading.md)
    for the full worked example.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("retire")
            if isinstance(raw, bool):
                return raw
    return True


#: Default quiet window (seconds) the live-session guard waits, past a
#: scope's most recent transcript activity, before treating that scope's
#: owning session as closed (issue athenaeum#1728). 30 minutes.
DEFAULT_LIVE_SESSION_GUARD_QUIET_WINDOW_SECONDS = 1800


def resolve_live_session_guard_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the move-then-retire live-session guard opt-out (issue athenaeum#1728).

    Resolved from ``librarian.live_session_guard`` in ``athenaeum.yaml``.

    The move-then-retire pass (issue athenaeum#261) must not retire a memory
    file while the Claude Code session that owns its scope is still live --
    doing so races a session that might still amend or contradict the fact
    on disk. This guard is DEFAULT-ON: only ``librarian.live_session_guard:
    false`` turns it off, and the ``athenaeum run --no-live-session-guard``
    CLI flag overrides to off at the call site. No seed in ``_DEFAULTS``
    (issue athenaeum#231) -- the default lives here in code so it stays
    reachable. Non-bool yaml values fall through to the default (on).

    This is a deliberate, kept-configurable default: it exists so an
    operator running athenaeum against a scope they KNOW has no live
    session owner (for example a one-off batch import with no Claude Code
    transcript ever written for that scope) can set this ``false`` to get
    the pre-athenaeum#1728 retire behaviour back and stop files piling up
    HELD for a session that will never close. Held files are always counted
    and named in the run summary and ``--dry-run`` report regardless.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("live_session_guard")
            if isinstance(raw, bool):
                return raw
    return True


def resolve_live_session_guard_quiet_window_seconds(
    config: dict[str, Any] | None,
) -> int:
    """Resolve the live-session guard's quiet window in seconds (issue athenaeum#1728)
    from ``librarian.live_session_guard_quiet_window_seconds``.

    A scope is treated as still live when one of its Claude Code transcripts
    (``<projects_root>/<scope>/*.jsonl``) was modified within this many
    seconds of "now" -- the fallback signal used when no session-end marker
    for the scope is newer than the candidate file (see
    :mod:`athenaeum.live_session_guard`). Defaults to
    :data:`DEFAULT_LIVE_SESSION_GUARD_QUIET_WINDOW_SECONDS` (30 minutes).
    ``bool`` (an ``int`` subclass) and non-positive/non-int yaml values fall
    through to the default. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("live_session_guard_quiet_window_seconds")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
    return DEFAULT_LIVE_SESSION_GUARD_QUIET_WINDOW_SECONDS


def resolve_push_after_run(config: dict[str, Any] | None) -> bool:
    """Resolve the post-run ``git push`` opt-in (issue athenaeum#284).

    Closes the move-then-retire recovery gap: a scheduled nightly ``athenaeum
    run`` commits locally but, without this opt-in, never pushes — so the
    git-only retired-raw recovery story only holds on the machine that ran
    the librarian. With ``librarian.push_after_run: true`` (or the
    ``athenaeum run --push`` CLI override), the librarian invokes ``git push``
    after a successful run that produced at least one commit, using the
    operator's ambient git credentials. Default OFF: no push without explicit
    opt-in, and athenaeum itself handles no tokens/secrets. No seed in
    ``_DEFAULTS`` (issue athenaeum#231). Non-bool yaml values fall through to off.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("push_after_run")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_hold_unscreened_raw(config: dict[str, Any] | None) -> bool:
    """Resolve ``librarian.hold_unscreened_raw`` (athenaeum#3178).

    A boolean, default ``True``; read beside ``librarian.push_after_run``. A value
    that is not a boolean is a configuration error and fails the run.

    **When it takes effect.** Only when at least one routing or discard rule is
    configured (``sensitivity.routing.enabled`` is on, or any ``storage.routes``
    rule exists). With no rule nothing is held, whatever the value, and every
    commit is exactly what it was. The hold is off only when the key is set to
    ``false`` explicitly.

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
    or discarded value, by path and class only.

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


def resolve_push_remote(config: dict[str, Any] | None) -> str:
    """Resolve the post-run push remote from ``librarian.push_remote`` (athenaeum#284).

    Defaults to ``origin`` — the conventional name the knowledge repo's
    remote will carry on every operator we ship to. A non-string or empty
    yaml value falls through to the default.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("push_remote")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return "origin"


def resolve_push_branch(config: dict[str, Any] | None) -> str | None:
    """Resolve the post-run push branch from ``librarian.push_branch`` (athenaeum#284).

    Returns ``None`` when unset (the librarian will push the knowledge repo's
    current branch, which is what nightly schedulers expect). A non-string
    or empty yaml value also returns ``None``.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("push_branch")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return None


def resolve_pull_before_run(config: dict[str, Any] | None) -> bool:
    """Resolve the pre-run ``git pull`` opt-in (issue athenaeum#399).

    Symmetric to :func:`resolve_push_after_run` (athenaeum#284): with
    ``librarian.pull_before_run: true`` (or the ``athenaeum run --pull`` CLI
    override), the librarian invokes ``git pull --ff-only --autostash`` on
    the knowledge repo BEFORE the run starts, so the run compiles against
    origin's latest instead of a possibly-stale local checkout. Default OFF:
    a fresh install must never side-effect an operator's git remote, and
    athenaeum itself handles no credentials — pulls (like pushes) rely
    entirely on the operator's ambient git auth (credential helper / SSH).

    There is no shipped nightly cron wrapper in this repo, so pull and push
    both stay independently opt-in via yaml/CLI rather than being bundled
    into an assumed scheduler script. An operator wanting full bidirectional
    sync sets both ``pull_before_run: true`` and ``push_after_run: true`` in
    ``athenaeum.yaml``. Non-bool yaml values fall through to the default
    (off).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("pull_before_run")
            if isinstance(raw, bool):
                return raw
    return False


# Default glob patterns for inherently-throwaway auto-memory scope dirs
# (issue athenaeum#278). These live in the CONFIG LAYER on purpose: the discover /
# prune pipeline logic carries no host-specific scope literals, it only asks
# this resolver for the active glob set. An operator overrides or extends the
# set via ``athenaeum.yaml`` ``librarian.ephemeral_scopes``. Patterns are
# matched against the scope DIRECTORY NAME with :func:`fnmatch.fnmatch`.
# No seed in ``_DEFAULTS`` (issue athenaeum#231) -- the default lives here so it stays
# reachable and a user-set key is treated as authoritative.
_DEFAULT_EPHEMERAL_SCOPES: tuple[str, ...] = (
    "*hestia-routine*",
    "*var-folders*",
    "*private-tmp*",
    # Anchored to the hyphenated throwaway form (`...-cctest-...`) on purpose:
    # a bare ``*cctest*`` would also catch a legitimately-named project dir
    # such as ``-Users-alice-Code-cctest-harness``.
    "*-cctest-*",
)


def resolve_ephemeral_scopes(config: dict[str, Any] | None) -> list[str]:
    """Resolve glob patterns for throwaway auto-memory scope dirs (issue athenaeum#278).

    Returns the operator's ``librarian.ephemeral_scopes`` list when set
    (authoritative -- it REPLACES the defaults so an operator owns the full
    set), else the built-in :data:`_DEFAULT_EPHEMERAL_SCOPES`. A present-but-
    empty list disables scope-based ephemeral classification entirely.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict) and "ephemeral_scopes" in cfg:
            raw = cfg.get("ephemeral_scopes")
            if isinstance(raw, list):
                return [str(g).strip() for g in raw if isinstance(g, str) and str(g).strip()]
    return list(_DEFAULT_EPHEMERAL_SCOPES)


def resolve_operational_markers(config: dict[str, Any] | None) -> list[str]:
    """Resolve content markers for operational auto-memory families (issue athenaeum#278).

    These are lower-cased substrings; the classifier requires a MULTI-SIGNAL
    match (>= 2 distinct markers present) before it will drop an intake on
    markers alone, so a single incidental word can never clobber a legit
    architecture note. DEFAULT-EMPTY: a fresh install never classifies on
    markers -- only the operator opts in via ``librarian.operational_markers``.
    No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("operational_markers")
            if isinstance(raw, list):
                return [
                    str(m).strip().lower() for m in raw if isinstance(m, str) and str(m).strip()
                ]
    return []


def resolve_non_intake_sources(config: dict[str, Any] | None) -> set[str]:
    """Resolve `raw/<source>/` dirs excluded from entity intake, from
    ``librarian.non_intake_sources`` (issue athenaeum#843).

    A source directory named here is skipped WHOLE by
    :func:`athenaeum.intake.discover_raw_files` — none of its files become
    entity intake. This is for a tool that writes its own OPERATIONAL
    artifacts into ``raw/<source>/`` (the same tree ``remember()``-authored
    content uses): action logs, launchd logs, state dumps. Those match the
    ``*.md`` / ``*.jsonl`` glob and are not correction-batch envelopes, so
    without this knob they enter ``tier2_classify`` → ``tier3_derive_actions`` as if
    they were memory content, and a multi-megabyte log gets read whole and
    handed to the classifier.

    Generalizes the hardcoded ``source == "answers"`` skip (issue
    athenaeum#414), which stays as-is: this is a SECOND, operator-controlled
    mechanism alongside it, so the next occurrence is a config change rather
    than another patch to ``discover_raw_files``.

    Matched against ``source_dir.name`` exactly (no globbing, no case folding
    — a directory name on disk is what it is). DEFAULT-EMPTY: a fresh install
    excludes nothing, so unconfigured discovery is byte-identical to
    pre-athenaeum#843 behaviour. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("non_intake_sources")
            if isinstance(raw, list):
                return {s.strip() for s in raw if isinstance(s, str) and s.strip()}
    return set()


def resolve_preserved_log_dir(config: dict[str, Any] | None) -> str | None:
    """Resolve the preserved-log area from ``librarian.preserved_log_dir`` (issue athenaeum#837).

    A **preserved log is a source document, not intake.** The operator names a
    folder under the knowledge root here — e.g. ``preserved_log_dir: logs`` —
    and declares that its contents are artifacts to be kept whole, referenced
    as provenance, and never compiled into wiki prose. The `preserve`
    disposition (:mod:`athenaeum.rules`) MOVES a matching raw file into it.

    Why a directory OUTSIDE ``raw/`` rather than another flag on a file that
    stays put. `retain` (athenaeum#903) already covers "mark it exempt where it
    lies", and that is the weaker guarantee: the file remains in the intake
    tree, so every future mechanism that walks ``raw/`` must remember to
    consult the exempt manifest, and a manifest that fails open (by design —
    see :mod:`athenaeum.compiled_exempt`) silently re-offers it. Moving the
    file makes the guarantee structural instead of advisory: a preserved log
    is not skipped by discovery, it is *not discoverable*, because
    :func:`athenaeum.intake.discover_raw_files` only ever walks ``raw/``.

    Returns the operator's value as a **relative POSIX path string**, or
    ``None`` when unset or unusable. Rejected (with a ``log.warning``, never a
    raise — an unusable value must not take the nightly run down): an absolute
    path, and any value escaping the knowledge root via ``..``.

    This key is deliberately scoped to the LOCAL, in-repo case only — an
    operator who needs a preserved artifact to land outside the knowledge
    root uses ``librarian.preserved_log_adapter`` instead (see
    :func:`resolve_preserved_log_adapter`, issue athenaeum#1132), which routes
    through a registered :mod:`athenaeum.storage` adapter whose resolved root
    may be absolute. Before athenaeum#1132 the absolute/escaping rejection here was
    reasoned as a blanket prohibition — "outside the repo it is neither
    versioned nor recoverable" — but S3 (issue athenaeum#978) replaced the old
    ``.git``-existence gate with a declared, per-store
    ``Store.capabilities.versioned``/recoverability capability that a
    non-git surface can satisfy on its own terms. "Outside the repo" is
    therefore no longer categorically unrecoverable, it is a property of
    whichever store an artifact is routed through — checked there, not
    assumed impossible here. This resolver still refuses an absolute or
    escaping value, but now simply because THIS key's contract is "a
    directory under the knowledge root": a scoping rule, not a
    recoverability argument.

    DEFAULT-NONE: a fresh install has no preserved area, so a `preserve` rule
    is inert until an operator configures one (the feature is opt-in twice
    over — the area AND a rule). No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if not isinstance(config, dict):
        return None
    cfg = config.get("librarian")
    if not isinstance(cfg, dict):
        return None
    raw = cfg.get("preserved_log_dir")
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = raw.strip()
    if PurePosixPath(candidate).is_absolute() or Path(candidate).is_absolute():
        logger.warning(
            "librarian.preserved_log_dir %r is an absolute path — this key is "
            "scoped to the local, in-repo preserved area; use "
            "librarian.preserved_log_adapter (issue athenaeum#1132) to route "
            "outside the knowledge root. Ignoring (issue athenaeum#837).",
            candidate,
        )
        return None
    parts = PurePosixPath(candidate).parts
    if any(p == ".." for p in parts):
        logger.warning(
            "librarian.preserved_log_dir %r escapes the knowledge root via "
            "'..' — ignoring (issue athenaeum#837).",
            candidate,
        )
        return None
    normalized = PurePosixPath(candidate).as_posix().strip("/")
    return normalized or None


def resolve_preserved_log_adapter(config: dict[str, Any] | None) -> str | None:
    """Resolve the preserved-log routing adapter from
    ``librarian.preserved_log_adapter`` (issue athenaeum#1132).

    Names a registered ``storage.adapters.<name>`` (see
    :mod:`athenaeum.storage`) that the `preserve` disposition
    (:mod:`athenaeum.rules`) should route through INSTEAD of the local,
    in-repo area :func:`resolve_preserved_log_dir` names — the seam that lets
    a preserved log land outside the knowledge git repo (a different
    filesystem, a mounted corpus, an operator-defined adapter whose
    ``surface_root`` is absolute), which ``preserved_log_dir`` structurally
    cannot do. When both keys are set, the adapter wins and the rules engine
    logs a warning that it shadows ``preserved_log_dir`` — see
    :mod:`athenaeum.rules`'s `preserve` branch.

    This resolver only reads the operator's raw string; it does **not**
    validate that the named adapter actually exists — that check belongs to
    :mod:`athenaeum.storage` (:func:`athenaeum.storage.available_adapters`),
    which this L2 config module must not import (it would cycle back:
    ``storage.py`` already imports ``config.py`` to resolve its own adapter
    definitions). The caller resolving an unknown adapter name raises
    :class:`athenaeum.storage.StorageConfigError` loudly rather than
    silently falling back to the local directory.

    Returns ``None`` when unset or blank — DEFAULT-NONE, matching
    :func:`resolve_preserved_log_dir`: a fresh install has no adapter
    override configured. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if not isinstance(config, dict):
        return None
    cfg = config.get("librarian")
    if not isinstance(cfg, dict):
        return None
    raw = cfg.get("preserved_log_adapter")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return raw.strip()


def resolve_min_cluster_cohesion(config: dict[str, Any] | None) -> float:
    """Resolve the cluster-cohesion floor from ``librarian.min_cluster_cohesion`` (athenaeum#278).

    The cross-scope ``similarity`` clustering path over-clusters: single-linkage
    chains a coherent source doc together with vaguely-similar operational
    session-notes from many OTHER scopes into one LOW-COHESION blend page. The
    floor lets the merge pass refuse to materialize such a cluster into a
    durable ``wiki/auto-*.md`` page: a cluster whose ``cluster_centroid_score``
    (mean intra-cluster cosine) is strictly BELOW this floor AND which spans at
    least :func:`resolve_min_cluster_cohesion_scopes` distinct origin scopes is
    suppressed. Its raw members stay in place (not retired) for a coherent
    cluster to pick up later.

    DEFAULT 0.0 (OFF): athenaeum ships to PyPI, and the clean ~0.47 cohesion gap
    is specific to one corpus -- a baked-in non-zero floor could suppress
    legitimate clusters in a corpus with a different cohesion distribution.
    Operators opt in via ``athenaeum.yaml``. No seed in ``_DEFAULTS`` (athenaeum#231) so
    the code default stays reachable. ``bool`` (an ``int`` subclass) and
    non-numeric / negative yaml values fall through to 0.0 (off).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("min_cluster_cohesion")
            if raw is None or isinstance(raw, bool):
                return 0.0
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return 0.0
            if value > 0.0:
                return value
    return 0.0


def resolve_min_cluster_cohesion_scopes(config: dict[str, Any] | None) -> int:
    """Resolve the distinct-origin-scope floor for the cohesion gate (athenaeum#278).

    The cohesion floor (:func:`resolve_min_cluster_cohesion`) only suppresses a
    cluster that ALSO spans at least this many distinct ``origin_scopes`` -- the
    cross-scope over-cluster signature. Gating on scope count too prevents
    false-suppression of a low-cohesion SINGLE-scope cluster (legitimately
    diverse intake from one project) or a small 2-3 scope coherent cluster.

    DEFAULT 4: observed over-clusters span 8-17 origin scopes while legitimate
    auto-memory pages span 1-3, so a floor of 4 sits in the clean margin. No
    seed in ``_DEFAULTS`` (athenaeum#231). ``bool`` and non-int / ``< 2`` yaml values
    fall through to the default.
    """
    default = 4
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("min_cluster_cohesion_scopes")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 2:
                return raw
    return default


def resolve_wiki_dedupe_min_body_chars(config: dict[str, Any] | None) -> int:
    """Resolve the wiki-dedupe eligibility body-length floor from
    ``librarian.wiki_dedupe_min_body_chars`` (issue athenaeum#1252).

    ``athenaeum.wiki_dedupe.discover_wiki_dedupe_candidates`` excludes a
    candidate page whose body (post-frontmatter, stripped) is shorter than
    this many characters. Rationale, from athenaeum#1252's corpus-level
    characterization (counts only, see the issue and the module docstring
    of ``wiki_dedupe.py`` for the full measurement): issue athenaeum#1140's
    chunk-and-mean-pool fix only DILUTES a structurally uniform lede's
    contribution to a page's pooled vector when there is a SECOND chunk to
    average it against. A page short enough to fit in one
    :data:`athenaeum.wiki_dedupe._CHUNK_CHARS`-sized chunk gets a mean-pool
    of exactly one vector -- a mathematical no-op, byte-identical to the
    pre-athenaeum#1140 whole-page embedding -- so athenaeum#1140 provides it
    ZERO protection against boilerplate-lede dominance. A two-chunk page
    (one lede chunk + one body chunk, the modal shape in the operator's
    live corpus) gets only 50% dilution, the weakest non-zero case. This
    floor lets an operator exclude that short end of the eligible
    population from vector-similarity candidacy entirely -- a
    deterministic, LLM-free gate -- rather than trust a similarity score
    computed over one or two chunks where the boilerplate signal
    dominates.

    DEFAULT 0 (OFF): whether a given corpus's short pages are actually
    driving over-clustering is corpus-specific and was NOT re-measured
    against the live embedder (blocked in the environment that produced
    this fix -- see the issue). Shipping a non-zero default would silently
    change which pages are eligible for merge/dedup comparison across the
    operator's whole corpus without a live re-measurement to justify a
    specific cutoff. Operators opt in via ``athenaeum.yaml`` once they can
    re-measure cluster composition at a chosen floor. No seed in
    ``_DEFAULTS`` (athenaeum#231) so the code default stays reachable.
    ``bool`` (an ``int`` subclass) and non-int / ``<= 0`` yaml values fall
    through to 0 (off) -- mirrors :func:`resolve_min_cluster_cohesion`'s
    coercion contract.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("wiki_dedupe_min_body_chars")
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = int(raw)
                except (TypeError, ValueError):
                    return 0
                if value > 0:
                    return value
    return 0


def resolve_max_merge_sources(config: dict[str, Any] | None) -> int:
    """Resolve the resolver merge-proposal source-count cap (athenaeum#400).

    The resolver's merge-proposal path (``propose_merge`` → ``_pending_merges.md``)
    had no size cap, so a degenerate over-cluster — 1,600+ source memories folded
    into one proposed page at ~0.33 confidence — was emitted (and re-emitted every
    run) to the human queue. A merge above this many sources is by definition not
    the pairwise / small-group refinement a merge proposal is for, so it is
    suppressed before it reaches ``_pending_merges.md`` (neither proposed nor
    escalated as a pending question).

    DEFAULT 5 (active) — tightened from 25 (athenaeum#421, settled design). A merge
    PROPOSAL is a pairwise / small-group refinement; a fold of more than ~5
    sources is not that shape, and complete-linkage (athenaeum#421) means the members of
    a genuine small merge are mutually similar, so 5 sits well inside the
    legitimate-merge margin while excluding the observed 1,600-1,700-source
    degenerates decisively. (The pooled contradiction-cluster path that the
    wider size-25 cap used to govern was retired along with the C4 detector;
    this cap is specifically the merge-PROPOSAL fan-in.)
    Env ``ATHENAEUM_MAX_MERGE_SOURCES`` > yaml ``librarian.max_merge_sources`` >
    this default; ``0`` (or negative) disables the cap. No seed in ``_DEFAULTS``
    (athenaeum#231) so the code default stays reachable. ``bool`` and non-numeric yaml
    values fall through to the default.
    """
    default = 5
    # Issue athenaeum#524 (M2): a parsed env value is authoritative (0/negative disables
    # the cap); a malformed value now logs a WARNING instead of silently
    # falling back to the default.
    value = _env_number("ATHENAEUM_MAX_MERGE_SOURCES", int)
    if value is not None:
        return value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("max_merge_sources")
            if isinstance(raw, int) and not isinstance(raw, bool):
                return raw
    return default


def resolve_min_merge_confidence(config: dict[str, Any] | None) -> float:
    """Resolve the resolver merge-proposal confidence floor (athenaeum#400).

    A second, opt-in gate on the merge-proposal path: a proposal whose resolver
    confidence is strictly below this floor is suppressed before it reaches
    ``_pending_merges.md``. Complements :func:`resolve_max_merge_sources` — the
    size cap catches the degenerate over-clusters by shape, this lets an operator
    additionally keep low-confidence small merges out of the human queue.

    DEFAULT 0.0 (OFF): a baked-in confidence floor is a corpus-specific product
    call (what confidence a human wants to review is deployment-dependent), so it
    ships disabled and is opt-in via ``athenaeum.yaml`` — mirroring
    :func:`resolve_min_cluster_cohesion`. Env ``ATHENAEUM_MIN_MERGE_CONFIDENCE`` >
    yaml ``librarian.min_merge_confidence`` > this default. No seed in
    ``_DEFAULTS`` (athenaeum#231). Issue athenaeum#524 (M1): a parsed env value is authoritative
    over yaml — ``ATHENAEUM_MIN_MERGE_CONFIDENCE=0`` (or negative) disables the
    floor even when yaml sets one, instead of silently falling through. A
    malformed env value logs a WARNING (M2, via :func:`_env_number`) and falls
    back to yaml. A ``bool`` / non-numeric / ``<= 0`` yaml value falls through
    to 0.0 (off).
    """
    value = _env_number("ATHENAEUM_MIN_MERGE_CONFIDENCE", float)
    if value is not None:
        # Issue athenaeum#524 (M1): the parsed env value is authoritative over yaml.
        # ATHENAEUM_MIN_MERGE_CONFIDENCE=0 disables the floor even when yaml
        # sets one — an emergency override that previously failed the `> 0.0`
        # guard and silently fell through to the yaml value. A negative value
        # clamps to 0.0 (off). This reconciles the knob with its neighbour
        # resolve_max_merge_sources, where 0 already disables authoritatively.
        return max(0.0, value)
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("min_merge_confidence")
            if raw is None or isinstance(raw, bool):
                return 0.0
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return 0.0
            if value > 0.0:
                return value
    return 0.0


#: Default for :func:`resolve_wiki_dedupe_min_confidence` -- the pair-cosine
#: floor below which the wiki-dedupe pass archives a ``duplicate`` proposal
#: instead of queueing it. Set from the operator-labeled 60-item eval in
#: athenaeum#2080: 0 of 35 proposals below 0.70 and 1 of 40 below 0.75 were
#: real duplicates, while 11 of 20 at 0.75+ were.
DEFAULT_WIKI_DEDUPE_MIN_CONFIDENCE = 0.75


def resolve_wiki_dedupe_min_confidence(config: dict[str, Any] | None) -> float:
    """Resolve the wiki-dedupe proposal cosine-confidence floor (athenaeum#2080).

    The wiki-dedupe pass records each candidate pair's embedding cosine as its
    ``confidence``. A pair the comparator rules ``duplicate`` whose confidence
    is strictly below this floor is NOT queued for a human: it is archived with
    a ``below_confidence_floor`` outcome in the dedupe attribution snapshot
    (the verdict itself is still ledgered). The floor is a queue-side filter,
    never a verdict input -- the comparator never sees it. It is only applied
    to cosines from the real embedder; the hashing-trick fallback embedder's
    scores are on a different scale and are recorded but never gated on.

    DEFAULT 0.75. Env ``ATHENAEUM_WIKI_DEDUPE_MIN_CONFIDENCE`` > yaml
    ``librarian.wiki_dedupe_min_confidence`` > this default. A parsed env value
    is authoritative over yaml (``0`` or negative disables the floor); a
    malformed env value logs a WARNING and falls back to yaml. A ``bool`` or
    non-numeric yaml value falls back to the default; ``0`` or negative yaml
    disables the floor.
    """
    value = _env_number("ATHENAEUM_WIKI_DEDUPE_MIN_CONFIDENCE", float)
    if value is not None:
        return max(0.0, value)
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("wiki_dedupe_min_confidence")
            if raw is not None and not isinstance(raw, bool):
                try:
                    return max(0.0, float(raw))
                except (TypeError, ValueError):
                    pass
    return DEFAULT_WIKI_DEDUPE_MIN_CONFIDENCE


def resolve_intake_runtime_floor(config: dict[str, Any] | None) -> float:
    """Resolve ``librarian.intake_runtime_floor`` (issue athenaeum#1102).

    Reserves a MINIMUM share of ``max_runtime`` for the intake path that
    feeds C4 (auto-memory C2 cluster / C3 merge / C4 contradiction-detect /
    resolve) — the phase :func:`athenaeum.librarian.librarian_entity_runtime_share`
    (athenaeum#440) *caps* the entity phase against, but never itself
    *guarantees* anything to the phases after it. athenaeum#608 needs an
    honest per-contract LLM schema-mismatch rate and cannot compute one: the
    resolution contract had 7 observations because the resolver made ~1 call
    on the 2026-08-06 run, and the entity phase's wall-clock overrun (93.6%
    of a 3944s window on 3 files) is why. This floor is the lever an operator
    can arm to reserve intake a guaranteed minimum of the SAME wall-clock
    window ``entity_runtime_share`` already caps the entity phase against —
    :func:`athenaeum.librarian._arm_run_deadline` combines the two by taking
    the EARLIER (tighter) of the two candidate entity deadlines, so whichever
    constraint binds actually wins.

    **Unit (deliberate choice, athenaeum#1102):** a fraction of ``max_runtime``
    WALL-CLOCK, mirroring ``entity_runtime_share`` exactly — not an LLM-call
    count, even though calls are the resource athenaeum#608 ultimately counts.
    The nightly window itself is wall-clock, the athenaeum#1102 motivating
    data (entity consuming 93.6% of wall-clock while nowhere near
    ``max_api_calls``) is a wall-clock-shaped failure, and the entity phase
    already stops independently on the run-level call ceiling
    (``ctx.usage.api_calls >= ctx.max_api_calls``) regardless of this floor —
    a calls-based floor would duplicate a cap that already exists. What nothing
    guarantees today is that the entity phase leaves intake any WALL-CLOCK
    TIME to spend its own calls in; that is exactly what this floor reserves.

    DEFAULT 0.0 (OFF, issue athenaeum#1102 AC4): arming this needs a value
    chosen against measured figures (athenaeum#608's own review) — an operator
    decision, out of scope for this issue. No seed in ``_DEFAULTS`` (athenaeum#231)
    so the code default stays reachable. With the key unset, phase scheduling
    is byte-for-byte identical to before this issue.

    Only ``0 < floor < 1`` reserves anything (AC6: a non-positive or malformed
    value falls through to disabled, matching :func:`resolve_max_merge_sources`'s
    own "0 disables" convention — env authoritative including a parsed zero or
    negative value, via :func:`_env_number`, which WARNs on a genuinely
    malformed value rather than swallowing it silently). AC7: a floor ``>= 1.0``
    (reserving the WHOLE window or more) is REFUSED, not clamped — it falls
    through to disabled exactly like any other out-of-range value, mirroring
    :func:`athenaeum.librarian.librarian_entity_runtime_share`'s own
    ``0 < share < 1`` guard. Refusing (rather than clamping to some
    less-than-1 ceiling) means a misconfigured floor can never invert the
    starvation this issue fixes by starving the ENTITY phase instead — the
    reserve simply does not arm, which is the same as never having set the
    key.

    Env ``ATHENAEUM_INTAKE_RUNTIME_FLOOR`` > yaml
    ``librarian.intake_runtime_floor`` > this default (``0.0``).
    """
    default = 0.0

    def _in_range(value: float) -> float:
        return value if 0.0 < value < 1.0 else default

    env_value = _env_number("ATHENAEUM_INTAKE_RUNTIME_FLOOR", float)
    if env_value is not None:
        return _in_range(env_value)
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("intake_runtime_floor")
            if raw is None or isinstance(raw, bool):
                return default
            try:
                yaml_value = float(raw)
            except (TypeError, ValueError):
                return default
            return _in_range(yaml_value)
    return default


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
    value = _env_number(env_var, float)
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


def resolve_unmarked_sentence_max_ratio(config: dict[str, Any] | None) -> float:
    """Resolve the tolerated share of UNCITED prose sentences on a page (athenaeum#1730).

    A compiled page is itself a source for the level above
    (``docs/use-cases.md`` §3.5), so an agent following breadcrumbs needs the
    sentence it is reading to resolve to its own source. The deterministic
    post-check in :mod:`athenaeum.footnote_markers` counts prose sentences
    carrying no inline ``[^src-N]`` marker; a page whose ratio EXCEEDS this is
    surfaced in ``athenaeum status``.

    Warn-only, exactly like the page-size guardrail (``docs/why-athenaeum.md``
    §5) — nothing is ever blocked, rewritten, or refused on this number.

    Env ``ATHENAEUM_UNMARKED_SENTENCE_MAX_RATIO`` > yaml
    ``librarian.unmarked_sentence_max_ratio`` > default ``0.5``. Clamped to
    ``[0.0, 1.0]``; ``1.0`` tolerates an entirely uncited page and is the
    off switch. The default is deliberately loose: most of the corpus predates
    inline markers, and a guardrail that flags every page on the day it ships
    is one an operator learns to ignore.
    """
    return _resolve_sample_rate(
        config,
        env_var="ATHENAEUM_UNMARKED_SENTENCE_MAX_RATIO",
        key="unmarked_sentence_max_ratio",
        default=0.5,
    )


def resolve_audit_sample_rate_t2_approvals(config: dict[str, Any] | None) -> float:
    """Resolve the share of T2 approvals sampled for human audit (athenaeum#438).

    The calibration loop catches false-APPROVES: a random share of T2's
    approve verdicts is surfaced for a human to confirm or overturn. Env
    ``ATHENAEUM_AUDIT_SAMPLE_RATE_T2_APPROVALS`` > yaml
    ``librarian.audit_sample_rate_t2_approvals`` > default ``0.075`` (7.5%,
    the midpoint of the settled 5-10% band). Clamped to ``[0.0, 1.0]``.
    """
    return _resolve_sample_rate(
        config,
        env_var="ATHENAEUM_AUDIT_SAMPLE_RATE_T2_APPROVALS",
        key="audit_sample_rate_t2_approvals",
        default=0.075,
    )


def resolve_audit_sample_rate_t1_rejects(config: dict[str, Any] | None) -> float:
    """Resolve the share of T1 rejects sampled for human audit (athenaeum#438).

    The calibration loop catches false-REJECTS: a random share of T1's reject
    verdicts is surfaced for a human to confirm or overturn. Env
    ``ATHENAEUM_AUDIT_SAMPLE_RATE_T1_REJECTS`` > yaml
    ``librarian.audit_sample_rate_t1_rejects`` > default ``0.075`` (7.5%,
    the midpoint of the settled 5-10% band). Clamped to ``[0.0, 1.0]``.
    """
    return _resolve_sample_rate(
        config,
        env_var="ATHENAEUM_AUDIT_SAMPLE_RATE_T1_REJECTS",
        key="audit_sample_rate_t1_rejects",
        default=0.075,
    )


def resolve_audit_sample_rate_attribution(config: dict[str, Any] | None) -> float:
    """Resolve the share of above-threshold ATTRIBUTION placements sampled
    for human audit (issue athenaeum#2219, design
    ``docs/design/attribution-verification.md`` §8.3).

    A third calibration-sampling channel alongside the T1/T2 ones above,
    watching :func:`athenaeum.pii.place_contact_value`'s ``own`` /
    ``other-known`` / ``alias`` verdicts (:data:`athenaeum.calibration.
    ATTRIBUTION_TIER_NAME`) through the SAME :func:`athenaeum.calibration.
    sample_tier_decision` / ``should_sample`` primitives, not a new
    mechanism. Env ``ATHENAEUM_AUDIT_SAMPLE_RATE_ATTRIBUTION`` > yaml
    ``librarian.audit_sample_rate_attribution`` > default ``0.1`` (10%, the
    design's own stated default). Clamped to ``[0.0, 1.0]``.
    """
    return _resolve_sample_rate(
        config,
        env_var="ATHENAEUM_AUDIT_SAMPLE_RATE_ATTRIBUTION",
        key="audit_sample_rate_attribution",
        default=0.1,
    )


#: Default per-cluster cap on calibration audit items (issue athenaeum#2521).
DEFAULT_AUDIT_MAX_PER_CLUSTER = 5


def resolve_audit_max_per_cluster(config: dict[str, Any] | None) -> int:
    """Resolve the per-``cluster_id`` cap on calibration audit items (athenaeum#2521).

    :func:`athenaeum.calibration.sample_tier_decision` draws each ``(tier,
    proposal_id)`` independently at a flat rate
    (:func:`resolve_audit_sample_rate_t1_rejects` etc.) — a uniform per-item
    rate still lets one abnormally LARGE ``cluster_id`` dominate the sample
    purely by volume: every pairwise T1/T2 screen generated from one
    near-duplicate-page burst shares the same ``cluster_id``
    (:func:`athenaeum.cluster_comparator.t1_rejects_pair_paths` /
    :mod:`athenaeum.wiki_dedupe`), so a single oversized burst draws many
    more independent samples than a normal, small cluster at the identical
    rate. Observed live: 140+ of 158 human-reviewed T1-reject audit samples
    came from one such burst family (athenaeum#2521).

    This caps how many ``kind: "audit"`` records any one ``cluster_id`` may
    contribute to the calibration ledger; once a cluster has already
    reached the cap, further draws from it are skipped outright — the
    sample for that run is simply smaller, never backfilled from another
    cluster (a smaller, more representative sample is the point; silently
    reallocating the skipped slot would just move the skew elsewhere).
    Callers that have no ``cluster_id`` to offer (e.g. the ATTRIBUTION
    tier) are unaffected — the cap only applies when a caller supplies one.

    Env ``ATHENAEUM_AUDIT_MAX_PER_CLUSTER`` > yaml
    ``librarian.audit_max_per_cluster`` > :data:`DEFAULT_AUDIT_MAX_PER_CLUSTER`.
    ``<= 0`` disables the cap (every draw is kept, pre-athenaeum#2521 behavior).
    """
    value = _env_number("ATHENAEUM_AUDIT_MAX_PER_CLUSTER", int)
    if value is not None:
        return value
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            raw = librarian_cfg.get("audit_max_per_cluster")
            if raw is not None and not isinstance(raw, bool):
                try:
                    return int(raw)
                except (TypeError, ValueError):
                    return DEFAULT_AUDIT_MAX_PER_CLUSTER
    return DEFAULT_AUDIT_MAX_PER_CLUSTER


def resolve_default_acceptance_audit_sample_rate(config: dict[str, Any] | None) -> float:
    """Resolve the share of human DEFAULT-ACCEPTANCES sampled for second
    review (issue athenaeum#1996 ratchet guard 2).

    A "default acceptance" is a human answer to a queue item that accepts
    the item's ``proposed_default`` unmodified (see
    :func:`athenaeum.decision_framing.is_default_acceptance`) rather than
    overriding it. This population is RETIRED: an acceptance that originated
    from a human ``decision_answer`` is never sampled (reviewing your own
    ruling is circular), and every answer file reaches the sampler carrying
    that source, so in practice nothing is sampled. The knob and the sampling
    code path are kept; ``athenaeum calibration close-not-applicable`` closes
    any leftover pending audit items.
    This is the rubber-stamp-rate measurement's own sample
    rate -- deliberately a SEPARATE knob from
    :func:`resolve_audit_sample_rate_t1_rejects` /
    :func:`resolve_audit_sample_rate_t2_approvals`, even though all three
    resolve through the same :func:`athenaeum.calibration.should_sample`
    primitive, because this measures a different population (human
    default-acceptances, not T1/T2 tier verdicts) and an operator may
    reasonably want to sample it at a different rate.

    Env ``ATHENAEUM_DEFAULT_ACCEPTANCE_AUDIT_SAMPLE_RATE`` > yaml
    ``librarian.default_acceptance_audit_sample_rate`` > default ``0.1``
    (10% -- a looser default than the T1/T2 7.5%: this population is
    expected to be smaller per the effort-budget bounds, so a
    slightly higher rate still keeps the absolute review volume small).
    Clamped to ``[0.0, 1.0]``.
    """
    return _resolve_sample_rate(
        config,
        env_var="ATHENAEUM_DEFAULT_ACCEPTANCE_AUDIT_SAMPLE_RATE",
        key="default_acceptance_audit_sample_rate",
        default=0.1,
    )


def resolve_audit_sample_rate_agent_triage(config: dict[str, Any] | None) -> float:
    """Resolve the share of agent-triage resolutions sampled for human audit (athenaeum#1995).

    A second calibration-sampling channel alongside the T1/T2 ones above,
    for :mod:`athenaeum.triage`'s research-resolved ``decisions answer``
    submissions — reusing the SAME ``should_sample`` primitive
    (:func:`athenaeum.calibration.sample_triage_decision`) against the SAME
    ledger, keyed to a distinct tier name
    (:data:`athenaeum.calibration.TRIAGE_TIER_NAME`) rather than a new
    mechanism. Env ``ATHENAEUM_AUDIT_SAMPLE_RATE_AGENT_TRIAGE`` > yaml
    ``librarian.audit_sample_rate_agent_triage`` > default ``0.15`` (15%,
    roughly double the settled T1/T2 band — this is a brand-new automated
    channel with no track record yet, so a higher initial sampling share is
    the conservative choice until the confirmed-wrong rate
    (:func:`athenaeum.calibration.triage_confirmed_wrong_threshold_breached`)
    says otherwise). Clamped to ``[0.0, 1.0]``.
    """
    return _resolve_sample_rate(
        config,
        env_var="ATHENAEUM_AUDIT_SAMPLE_RATE_AGENT_TRIAGE",
        key="audit_sample_rate_agent_triage",
        default=0.15,
    )


def resolve_reasoning_tier_auditing_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the T1 reasoning-tier screen's opt-in (issue athenaeum#518). DEFAULT OFF.

    **Re-read as T1-ONLY as of issue athenaeum#1200.** Before athenaeum#1200 this single
    key gated BOTH the harmless T1 screen (reject-or-pass-up, no write
    authority) and T2's UNREVIEWED AUTO-APPLY (safe-class merges written to
    the wiki with no human review) together — one key arming two very
    different blast radii. athenaeum#1200 split them: this key now gates ONLY

    - the T1 reasoning screen in the merge path
      (:func:`athenaeum.merge.merge_clusters_to_wiki`) — a confident T1 reject
      drops a merge proposal before it reaches the human queue.

    T2's auto-apply authority now requires its OWN, separate, explicit
    opt-in — see :func:`resolve_reasoning_tier_t2_auto_apply_enabled`, which
    defaults OFF independent of this key's value (issue athenaeum#1200 AC3). The
    calibration display surface (``athenaeum calibration summary`` / the
    ``calibration_summary`` MCP tool) checks BOTH keys via
    :func:`resolve_reasoning_tier_any_screen_enabled`, not this function
    alone, so it stays accurate for a (T1 off, T2 on) config too.

    **Migration note for an existing config (issue athenaeum#1200 AC4/AC5):** a
    config that already sets ``librarian.reasoning_tier_auditing_enabled:
    true`` keeps its T1 screen exactly as before, but as of this change no
    longer also arms T2's auto-apply — T2 now requires the new key below to
    be set as well. This is a change in what the EXISTING key's value means,
    and it changes it in the safe direction only: it can only ever REMOVE
    auto-apply authority an old config previously had, never grant new
    authority a config didn't already have. To restore the exact
    pre-athenaeum#1200 combined behavior, add ONE line:
    ``librarian.reasoning_tier_t2_auto_apply_enabled: true``. See
    ``docs/reference/configuration.md``'s "Reasoning-tier screening" section for the
    full migration story.

    Env ``ATHENAEUM_REASONING_TIER_AUDITING_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.reasoning_tier_auditing_enabled`` >
    default ``False``. No seed in ``_DEFAULTS`` (issue athenaeum#231). Default OFF is
    deliberate: wiring the T1 screen changes what reaches the human merge
    queue, so it stays opt-in until an operator turns it on — production merge
    behavior is byte-identical to today until then. Non-bool yaml values and
    unrecognized env strings log a warning and fall through to the next source.
    """
    env_value = env_bool("ATHENAEUM_REASONING_TIER_AUDITING_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("reasoning_tier_auditing_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_reasoning_tier_t2_auto_apply_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve T2's unreviewed-auto-apply opt-in (issue athenaeum#1200). DEFAULT OFF.

    Split out of :func:`resolve_reasoning_tier_auditing_enabled` (issue
    athenaeum#1200): T1 (a harmless reject-or-pass-up screen with no write
    authority) and T2 (which can auto-apply a safe-class merge into the wiki
    with NO human review, via ``pending_merges.resolve_merge(...,
    auto_applied=True)``) used to share one flag. This key is T2's OWN,
    independent opt-in — resolved separately from, and NOT implied by,
    :func:`resolve_reasoning_tier_auditing_enabled` (T1's key). A config can
    set either key alone, both, or neither; T1 being on does not turn T2 on,
    and T2 being on does not require T1 (see
    :func:`athenaeum.merge.merge_clusters_to_wiki` — T2's screen call is
    gated by this value directly, exactly as T1's is gated by its own).

    Env ``ATHENAEUM_REASONING_TIER_T2_AUTO_APPLY_ENABLED``
    (``1``/``true``/``yes``/``on``, case-insensitive) > yaml
    ``librarian.reasoning_tier_t2_auto_apply_enabled`` > default ``False``.
    No seed in ``_DEFAULTS`` (issue athenaeum#231). **Default OFF regardless of
    the T1 key's value (issue athenaeum#1200 AC3)** — an operator who already
    has ``reasoning_tier_auditing_enabled: true`` in a live config does NOT
    get T2 auto-apply for free; it must be armed explicitly. Non-bool yaml
    values and unrecognized env strings log a warning and fall through to the next source.
    """
    env_value = env_bool("ATHENAEUM_REASONING_TIER_T2_AUTO_APPLY_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("reasoning_tier_t2_auto_apply_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_reasoning_tier_any_screen_enabled(config: dict[str, Any] | None) -> bool:
    """Whether EITHER reasoning-tier screen is armed (issue athenaeum#1200).

    ``resolve_reasoning_tier_auditing_enabled(config) or
    resolve_reasoning_tier_t2_auto_apply_enabled(config)`` — the calibration
    display surface (``athenaeum calibration summary``, the
    ``calibration_summary`` / ``review_audit_item`` MCP tools) uses this
    rather than the T1 key alone, so a (T1 off, T2 on) config — unusual, but
    not forbidden — still shows T2's sampled audit items instead of a
    misleading "tier auditing not enabled" that would hide an ACTIVELY
    auto-applying tier from the one loop meant to catch it being wrong.
    """
    return resolve_reasoning_tier_auditing_enabled(
        config
    ) or resolve_reasoning_tier_t2_auto_apply_enabled(config)


def resolve_reversible_verdict_auto_apply_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the five-verdict comparator's reversible-operation auto-apply
    opt-in (issue athenaeum#716). DEFAULT OFF.

    Gates whether :func:`athenaeum.verdict_effects.apply_verdict_effect` may
    ENACT a reversible operation automatically — today that means: the
    ``duplicate`` branch folding a pair into an existing canonical page
    (tombstoning the source, rewriting inbound links, recording a reversible
    merge-provenance entry) instead of only writing fold EVIDENCE and queuing
    it for a human. It does NOT gate :mod:`athenaeum.verdict_effects`'s
    pre-existing ``specialization`` -> ``refines:`` write (that write has been
    unconditional since issue athenaeum#715 shipped the comparator and is
    retained unchanged — see
    ``tests/test_verdict_effects.py::TestEF6SpecializationWritesRefines``),
    and it does not gate :mod:`athenaeum.supersession`'s own auto-apply
    decision for the ``contradiction`` branch (issue athenaeum#715's own
    conditions own that call entirely; this module only records what
    supersession decided).
    Every operation this key *can* arm is required by issue athenaeum#716 to
    be REVERSIBLE (see :mod:`athenaeum.unfold`) and to additionally require a
    FRESH verdict basis (:func:`athenaeum.verdicts.can_authorize_auto_operation`
    — a verdict marked stale by issue athenaeum#712's invalidation waves cannot
    authorize a NEW automatic fold even while this key is on; an operation
    already applied under an earlier, then-fresh verdict is unaffected either
    way). Anything irreversible (a ``contradiction`` that supersession could
    not decide, ``distinct``, ``underdetermined``) never reaches this gate at
    all — see :data:`athenaeum.verdict_effects.AUTO_APPLY_OPERATIONS` for the
    enumerated allowlist and its accompanying refusal test.

    Env ``ATHENAEUM_REVERSIBLE_VERDICT_AUTO_APPLY_ENABLED``
    (``1``/``true``/``yes``/``on``, case-insensitive) > yaml
    ``librarian.reversible_verdict_auto_apply_enabled`` > default ``False``.
    No seed in ``_DEFAULTS`` (issue athenaeum#231). **Default OFF for the first
    release**, mirroring :func:`resolve_reasoning_tier_t2_auto_apply_enabled`'s
    own rationale: flipping this changes what reaches the live corpus with no
    human in the loop, so it stays opt-in until an operator has watched the
    evidence/queue path's proposals for a while and decides to arm it
    deliberately — production behavior is byte-identical to pre-athenaeum#716
    until then. Non-bool yaml values and unrecognized env strings log a warning and fall through to
    the next source.
    """
    env_value = env_bool("ATHENAEUM_REVERSIBLE_VERDICT_AUTO_APPLY_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("reversible_verdict_auto_apply_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_name_similarity_threshold(config: dict[str, Any] | None) -> float:
    """Resolve the embedding cosine-similarity threshold for entity NAME
    resolution (athenaeum#1615).

    Gates :func:`athenaeum.entity_resolution.resolve_same_subject`'s
    candidate-generation stage: a normalized-name embedding must score at or
    above this threshold to even reach the tier-2 confirmation step. Below
    it, the candidate is never surfaced and the create path proceeds as
    today (`NoMatch`).

    Deliberately its OWN key — issue athenaeum#1615 AC6 is explicit that no
    code path may reuse `athenaeum.fingerprint._DEFAULT_RESOLVED_SIMILARITY_THRESHOLD`'s
    0.83, which was tuned for claim-pair resolution
    (matching two DESCRIPTIONS of a fact), not short entity names. A wrong
    merge here welds two real people/companies/projects together and is
    hard to detect, so this ships HIGHER than the claim-pair value: 0.90.
    Two independent normalized-name variants of the same subject (e.g.
    "Bryan Went" vs. "Bryan Went \U0001f981", which normalize identically
    via :func:`athenaeum.entity_resolution.normalize_name`) score at or near
    1.0, comfortably above 0.90; two DIFFERENT people who merely share a
    surname or a common given name sit well below it. No seed in
    ``_DEFAULTS`` (athenaeum#231) so the code default stays reachable. Env
    ``ATHENAEUM_NAME_SIMILARITY_THRESHOLD`` > yaml
    ``entity_resolution.name_similarity_threshold`` > this default. A
    malformed env value logs a WARNING (via :func:`_env_number`) and falls
    back to yaml/default; a ``bool``/non-numeric yaml value falls back to
    the default.
    """
    default = 0.90
    value = _env_number("ATHENAEUM_NAME_SIMILARITY_THRESHOLD", float)
    if value is not None:
        return value
    if isinstance(config, dict):
        cfg = config.get("entity_resolution")
        if isinstance(cfg, dict):
            raw = cfg.get("name_similarity_threshold")
            if raw is None or isinstance(raw, bool):
                return default
            try:
                return float(raw)
            except (TypeError, ValueError):
                return default
    return default


def resolve_delta_max_affected_clusters(config: dict[str, Any] | None) -> int:
    """Resolve the delta closure's affected-cluster cap (athenaeum#370 PR2, default 8).

    When the change-closure fixpoint pulls in MORE than this many clusters, the
    delta is no longer a small local update — the run falls back to a full
    whole-corpus compile (fallback trigger D2) rather than churning most of the
    corpus through the "delta" path. ``librarian.delta.max_affected_clusters``;
    ``bool`` and non-positive / non-int values fall through to the default.
    """
    default = 8
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            delta_cfg = cfg.get("delta")
            if isinstance(delta_cfg, dict):
                raw = delta_cfg.get("max_affected_clusters")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return default


def resolve_delta_max_affected_members(config: dict[str, Any] | None) -> int:
    """Resolve the delta closure's pooled-member cap (athenaeum#370 PR2, default 200).

    Companion to :func:`resolve_delta_max_affected_clusters`: when the pool of
    files entering the delta re-cluster exceeds this many members, fall back to
    a full compile (fallback trigger D2). Bounds the worst-case
    re-cluster cost so a pathological closure can never do MORE work than a full
    run. ``librarian.delta.max_affected_members``; ``bool`` and non-positive /
    non-int values fall through to the default.
    """
    default = 200
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            delta_cfg = cfg.get("delta")
            if isinstance(delta_cfg, dict):
                raw = delta_cfg.get("max_affected_members")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return default


def resolve_full_compile_every_days(config: dict[str, Any] | None) -> int:
    """Resolve the periodic whole-corpus reconciliation cadence (issue athenaeum#463,
    default 7 days) from ``librarian.full_compile_every_days``.

    The live-client delta path (athenaeum#463) is a corpus-consistency optimization
    over the auto-memory C2-C4 compile; this cadence is its backstop. When the
    last successful whole-corpus compile (:func:`athenaeum.librarian.
    _load_full_compile_stamp`) is at least this many days old — or there has
    never been one — the next run forces a whole-corpus compile regardless of
    the delta gate, re-entering any TTL-decayed auto-suppressions and
    resolving drift a delta pass could not see. Note this key lives directly
    under ``librarian``, NOT under ``librarian.delta`` (it also bounds the
    non-live delta path indirectly via the stamp, but is a run-cadence
    setting, not a delta-mechanism setting). ``bool`` and non-positive /
    non-int values fall through to the default.
    """
    default = 7
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("full_compile_every_days")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
    return default


# ---------------------------------------------------------------------------
# Reasoning-tier triggers (issue athenaeum#909): configurable backlog-depth,
# elapsed-interval, and nightly-backstop knobs consumed by
# :mod:`athenaeum.reasoning_triggers`'s pure evaluator. Every resolver here
# copies :func:`resolve_full_compile_every_days`'s exact int/bool/positive-int
# guard shape. Deliberately NOT seeded into ``_DEFAULTS`` (see the NOTE at
# ``_DEFAULTS``'s definition above) — each trigger's "disabled" state (``None``,
# not a magic sentinel int) is only representable when the key is absent, and
# seeding a default here would make "operator explicitly configured this"
# indistinguishable from "unset".
# ---------------------------------------------------------------------------


def resolve_reasoning_trigger_backlog_files(config: dict[str, Any] | None) -> int | None:
    """Resolve the backlog-depth-by-file-count trigger threshold (issue athenaeum#909)
    from ``librarian.reasoning_triggers.backlog_files``.

    When the pending-reasoning raw-intake backlog (:func:`athenaeum.intake.
    discover_raw_files`) reaches or exceeds this many files, the backlog-depth
    trigger fires (see :mod:`athenaeum.reasoning_triggers`). ``None`` (the
    default — key unset) DISABLES this trigger entirely; it never fires on
    file count. ``bool`` and non-positive / non-int values fall through to
    disabled, same as an unset key.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            triggers_cfg = cfg.get("reasoning_triggers")
            if isinstance(triggers_cfg, dict):
                raw = triggers_cfg.get("backlog_files")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return None


def resolve_reasoning_trigger_backlog_bytes(config: dict[str, Any] | None) -> int | None:
    """Resolve the backlog-depth-by-byte-count trigger threshold (issue athenaeum#909)
    from ``librarian.reasoning_triggers.backlog_bytes``.

    ``M bytes`` is the LITERAL on-disk size of pending raw intake (sum of
    :func:`athenaeum.intake.discover_raw_files`'s files' ``stat().st_size``,
    via :func:`athenaeum.intake.discover_raw_backlog_bytes`) — not a cost or
    token estimate. When the backlog reaches or exceeds this many bytes, the
    backlog-depth trigger fires (see :mod:`athenaeum.reasoning_triggers`).
    ``None`` (the default — key unset) DISABLES this trigger entirely.
    ``bool`` and non-positive / non-int values fall through to disabled, same
    as an unset key.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            triggers_cfg = cfg.get("reasoning_triggers")
            if isinstance(triggers_cfg, dict):
                raw = triggers_cfg.get("backlog_bytes")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return None


def resolve_reasoning_trigger_interval_hours(config: dict[str, Any] | None) -> int | None:
    """Resolve the elapsed-interval trigger threshold in hours (issue athenaeum#909)
    from ``librarian.reasoning_triggers.interval_hours``.

    When at least this many hours have elapsed since the last completed
    triggered reasoning run (see :mod:`athenaeum.reasoning_triggers` and the
    reasoning-trigger last-run stamp), the interval trigger fires regardless
    of backlog depth — so a quiet night still gets a bounded, incremental
    look rather than going dark until the nightly backstop. ``None`` (the
    default — key unset) DISABLES this trigger entirely. ``bool`` and
    non-positive / non-int values fall through to disabled, same as an unset
    key.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            triggers_cfg = cfg.get("reasoning_triggers")
            if isinstance(triggers_cfg, dict):
                raw = triggers_cfg.get("interval_hours")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return None


def resolve_reasoning_trigger_nightly_backstop_hours(
    config: dict[str, Any] | None,
) -> int:
    """Resolve the nightly-backstop trigger threshold in hours (issue athenaeum#909,
    default 24) from ``librarian.reasoning_triggers.nightly_backstop_hours``.

    Unlike the other three reasoning triggers, the backstop is always ON —
    tying reasoning to a single nightly window is exactly the failure mode
    athenaeum#909 removes (a bad night goes invisible for 24h). The backstop fires
    when at least this many hours have elapsed since the last completed
    triggered reasoning run AND no other trigger fired this evaluation (see
    :mod:`athenaeum.reasoning_triggers`) — it is the demoted fallback, not the
    primary path. ``bool`` and non-positive / non-int values fall through to
    the default.
    """
    default = 24
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            triggers_cfg = cfg.get("reasoning_triggers")
            if isinstance(triggers_cfg, dict):
                raw = triggers_cfg.get("nightly_backstop_hours")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return default


# ---------------------------------------------------------------------------
# Operator quiesce sentinel (issue athenaeum#1898): the config half of
# `athenaeum quiesce` / :mod:`athenaeum.quiesce`. One knob — the ceiling a
# `--for` request may not exceed — so a crashed or forgotten corpus-write
# lane can never pause the `--if-triggered` scheduler indefinitely by
# minting an enormous duration. Everything else the sentinel needs
# (holder/reason/created_at/expires_at) is supplied per-invocation on the
# CLI, not configured here.
# ---------------------------------------------------------------------------


def resolve_quiesce_max_hours(config: dict[str, Any] | None) -> int:
    """Resolve the quiesce sentinel's maximum ``--for`` duration in hours
    (issue athenaeum#1898, default 6) from ``librarian.quiesce.max_hours``.

    ``athenaeum quiesce --for <duration>`` (:mod:`athenaeum.quiesce`) rejects
    a request whose duration exceeds this many hours — see
    :func:`athenaeum.quiesce.write_quiesce`, which raises
    ``athenaeum.quiesce.QuiesceDurationExceeded`` rather than silently
    clamping. Like :func:`resolve_reasoning_trigger_nightly_backstop_hours`,
    this resolver is always ON — there is no "unset means unlimited" escape
    hatch, because an unbounded quiesce window would let one crashed lane's
    forgotten sentinel silently pause the scheduler forever, exactly the
    ``launchctl bootout`` fragility issue athenaeum#1898 replaces. ``bool``
    and non-positive / non-int values fall through to the default.
    """
    default = 6
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            quiesce_cfg = cfg.get("quiesce")
            if isinstance(quiesce_cfg, dict):
                raw = quiesce_cfg.get("max_hours")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return default


# ---------------------------------------------------------------------------
# Raw-intake retention limits (issue athenaeum#1269): configurable per-file and
# per-source-tree aggregate size ceilings on `raw/<source>/`. The knowledge
# root is a git repository -- its value is being small, diffable and
# reviewable -- and neither ceiling is a shape-rule match key (`shape-
# rules.md` §3 only matches `source`/`format`/`filename_glob`/
# `key_fingerprint`/`fields`/`unclaimed`). Both resolvers below are
# DEFAULT-NONE, no seed in ``_DEFAULTS`` (issue athenaeum#231): a fresh install
# imposes no limit at all, and an operator opts in to either or both
# independently. Crossing a threshold this arms is DETECTED AND REPORTED
# ONLY by :func:`athenaeum.intake.check_raw_retention` -- it never blocks
# intake, moves a file, or writes an exempt row.
# ---------------------------------------------------------------------------


def resolve_raw_retention_max_file_bytes(config: dict[str, Any] | None) -> int | None:
    """Resolve the per-file raw-intake size ceiling in bytes (issue athenaeum#1269)
    from ``librarian.raw_retention.max_file_bytes``.

    A single file anywhere under `raw/<source>/` at or above this many bytes
    is reported as an oversize file (`raw-oversize-file`, see
    :func:`athenaeum.intake.check_raw_retention`) — the file is never
    blocked, moved, or exempted, only named in the run summary. ``None``
    (the default — key unset) DISABLES this check entirely, matching a
    fresh install imposing no limit (issue athenaeum#231).

    Precedence: ``ATHENAEUM_RAW_RETENTION_MAX_FILE_BYTES`` env >
    ``librarian.raw_retention.max_file_bytes`` yaml > disabled. A malformed
    env value WARNs and falls through (see :func:`_env_number`); ``bool``
    (an ``int`` subclass) and non-int / non-positive values — env OR yaml —
    fall through to disabled, same as an unset key.
    """
    value = _env_number("ATHENAEUM_RAW_RETENTION_MAX_FILE_BYTES", int)
    if value is not None:
        return value if value > 0 else None
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            retention_cfg = cfg.get("raw_retention")
            if isinstance(retention_cfg, dict):
                raw = retention_cfg.get("max_file_bytes")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return None


def resolve_raw_retention_max_source_bytes(config: dict[str, Any] | None) -> int | None:
    """Resolve the per-source aggregate raw-intake size ceiling in bytes
    (issue athenaeum#1269) from ``librarian.raw_retention.max_source_bytes``.

    The SUM of every file's on-disk size anywhere under one
    `raw/<source>/` tree, at or above this many bytes, is reported as an
    oversize source (`raw-oversize-source`, see
    :func:`athenaeum.intake.check_raw_retention`) — nothing is blocked,
    moved, or exempted. This is the dimension a per-file-only limit cannot
    substitute for: it is what catches many individually-small files
    aggregating past a ceiling (the corpus that motivated this issue was
    943 MB across 2,247 files, ~420 KB average — a per-file threshold sized
    for git hygiene would not have fired on a single one of them).
    ``None`` (the default — key unset) DISABLES this check entirely (issue
    athenaeum#231).

    Precedence: ``ATHENAEUM_RAW_RETENTION_MAX_SOURCE_BYTES`` env >
    ``librarian.raw_retention.max_source_bytes`` yaml > disabled. Same
    malformed-env / bool-rejection / non-positive-falls-through-to-disabled
    contract as :func:`resolve_raw_retention_max_file_bytes`.
    """
    value = _env_number("ATHENAEUM_RAW_RETENTION_MAX_SOURCE_BYTES", int)
    if value is not None:
        return value if value > 0 else None
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            retention_cfg = cfg.get("raw_retention")
            if isinstance(retention_cfg, dict):
                raw = retention_cfg.get("max_source_bytes")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return None


def resolve_drain_warn_days(config: dict[str, Any] | None) -> int:
    """Resolve the backlog-drain ETA warning threshold in days (issue athenaeum#470,
    default 3) from ``librarian.drain_warn_days``.

    At the end of any run that leaves raw intake undrained (and in ``athenaeum
    status``), the backlog-drain advisor (:func:`athenaeum.drain_advisor.build_advisory`)
    projects time-to-drain from observed throughput and emits a WARNING — naming
    the one-command ``athenaeum drain`` remedy — only when that projection
    EXCEEDS this many days. Below the threshold the run stays silent. Lives
    directly under ``librarian`` (a run-cadence advisory, not a delta/merge
    knob). ``bool`` and non-positive / non-int values fall through to the
    default.
    """
    default = 3
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("drain_warn_days")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
    return default


def resolve_reindex_full_rehash_max_age_days(
    knowledge_dir: Path,
    config: dict[str, Any] | None = None,
) -> float:
    """Resolve the periodic full-re-hash backstop age in days (athenaeum#373, default 7).

    The athenaeum#370 stat pre-filter reuses a stored content hash whenever a file's
    ``(mtime_ns, size)`` match the manifest, so a content edit that preserved
    BOTH would slip past until a full re-hash. On an INCREMENTAL build, when the
    manifest has not recorded a full re-hash within this many days, the search
    backend re-reads and re-hashes EVERY file for one build (still applying the
    change delta incrementally — no full re-embed / FTS5 rebuild). Read from
    ``librarian.reindex.full_rehash_max_age_days``.

    ``0`` or negative => always re-hash; a very large value => effectively never.
    ``bool`` (an ``int`` subclass) and non-numeric values fall through to the
    default so ``full_rehash_max_age_days: yes`` cannot read as ``1``.
    """
    default = 7.0
    if config is None:
        config = _load_config_from_disk(knowledge_dir)
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            reindex_cfg = cfg.get("reindex")
            if isinstance(reindex_cfg, dict):
                raw = reindex_cfg.get("full_rehash_max_age_days")
                if not isinstance(raw, bool) and isinstance(raw, (int, float)):
                    return float(raw)
    return default


def resolve_lock_timeout(config: dict[str, Any] | None, *, default: float = 0.0) -> float:
    """Resolve the default run-lock wait (seconds) from env > yaml > 0 (athenaeum#309).

    The single-machine run lock (:mod:`athenaeum.storage.runlock`) fails fast by default
    when another ``athenaeum run`` (or other mutating command) already holds
    ``<knowledge_root>/.athenaeum.lock``. Operators who prefer a mutating
    command to WAIT rather than exit — e.g. a manual run overlapping the nightly
    cron — can set a default block window::

        librarian:
          lock_timeout: 300   # seconds; 0 = fail-fast (default)

    Precedence: ``ATHENAEUM_LOCK_TIMEOUT`` env, then ``librarian.lock_timeout``
    yaml, then the command's own default (``0``, fail-fast, except for
    ``athenaeum run``, which waits 3600 seconds; athenaeum#3362). An explicit
    ``0`` in env or yaml is honoured as fail-fast. The per-command ``--wait``
    flag overrides this.
    No seed in ``_DEFAULTS`` (athenaeum#231) so the code default stays reachable. ``bool``
    and non-numeric values fall through to the command's default (3600 for
    ``athenaeum run``, otherwise 0); a negative value means fail-fast (0).
    """
    # Issue athenaeum#528: malformed env now WARNs + falls back (was a silent hard-zero).
    value = _env_number("ATHENAEUM_LOCK_TIMEOUT", float)
    if value is not None:
        return value if value > 0 else 0.0
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("lock_timeout")
            if raw is None or isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if value > 0 else 0.0
    return default


def resolve_heartbeat_interval(config: dict[str, Any] | None) -> float:
    """Resolve the progress-heartbeat emit interval (seconds) (athenaeum#398).

    The dark-zone phases (the entity phase, issue athenaeum#800; T3 merge; C4
    contradiction detection; the athenaeum#290 wiki-dedup pass; the athenaeum#188
    re-resolve pass) emit a periodic ``librarian-heartbeat`` progress line via
    :class:`athenaeum.progress.PhaseHeartbeat`
    so a stall in one of these phases is visible in the log and detectable by
    a watchdog. This resolves how often (in seconds) a slow/wedged phase
    emits a tick::

        librarian:
          heartbeat_interval: 60   # seconds; <= 0 = emit every tick

    Precedence: ``ATHENAEUM_HEARTBEAT_INTERVAL`` env, then
    ``librarian.heartbeat_interval`` yaml, then ``60.0`` (default). ``bool``
    and non-numeric values fall through to the default. A value ``<= 0``
    means "emit every tick" and returns ``0.0`` (NOT the default — 0 is a
    valid, distinct configuration, unlike ``resolve_lock_timeout``'s
    fail-fast collapse).
    """
    default = 60.0
    # Issue athenaeum#528: malformed env now WARNs + falls back to yaml/default (was a
    # silent return-default that skipped yaml).
    value = _env_number("ATHENAEUM_HEARTBEAT_INTERVAL", float)
    if value is not None:
        return value if value > 0 else 0.0
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("heartbeat_interval")
            if raw is None or isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if value > 0 else 0.0
    return default


def resolve_lock_break_stale_after(config: dict[str, Any] | None) -> float | None:
    """Resolve the auto-break staleness threshold in seconds (athenaeum#397, default 6h).

    A contended :meth:`~athenaeum.storage.runlock.RunLock.acquire` auto-breaks a
    wedged-but-alive holder's lock — WITHOUT requiring a human to pass
    ``--force`` — once the holder's heartbeat age exceeds this many seconds.
    Six hours is comfortably above any healthy librarian run (and well below
    the pathological multi-hour wedge seen in issue athenaeum#396); operators can
    lower it once the librarian reliably refreshes the lock heartbeat::

        librarian:
          lock_break_stale_after: 21600   # seconds; <= 0 disables auto-break

    Precedence: ``ATHENAEUM_LOCK_BREAK_STALE_AFTER`` env, then
    ``librarian.lock_break_stale_after`` yaml, then ``21600.0`` (6h). ``bool``
    and non-numeric values fall through to the default. A value ``<= 0``
    disables auto-break entirely (returns ``None``).
    """
    default = 21600.0
    # Issue athenaeum#528: malformed env now WARNs + falls back (was silent return-default).
    value = _env_number("ATHENAEUM_LOCK_BREAK_STALE_AFTER", float)
    if value is not None:
        return value if value > 0 else None
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("lock_break_stale_after")
            if raw is None:
                return default
            if isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if value > 0 else None
    return default


def resolve_lock_warn_stale_after(config: dict[str, Any] | None) -> float | None:
    """Resolve the loud-warning staleness threshold in seconds (athenaeum#397, default 2h).

    A contended :meth:`~athenaeum.storage.runlock.RunLock.acquire` logs a prominent
    "likely wedged" warning naming the holder once its heartbeat age exceeds
    this many seconds — independent of (and typically lower than) the
    auto-break threshold, so an operator gets an early heads-up even when
    auto-break has not yet fired::

        librarian:
          lock_warn_stale_after: 7200   # seconds; <= 0 disables the warning

    Precedence: ``ATHENAEUM_LOCK_WARN_STALE_AFTER`` env, then
    ``librarian.lock_warn_stale_after`` yaml, then ``7200.0`` (2h). ``bool``
    and non-numeric values fall through to the default. A value ``<= 0``
    disables the warning entirely (returns ``None``).
    """
    default = 7200.0
    # Issue athenaeum#528: malformed env now WARNs + falls back (was silent return-default).
    value = _env_number("ATHENAEUM_LOCK_WARN_STALE_AFTER", float)
    if value is not None:
        return value if value > 0 else None
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("lock_warn_stale_after")
            if raw is None:
                return default
            if isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if value > 0 else None
    return default


def resolve_lock_heartbeat_interval(config: dict[str, Any] | None) -> float:
    """Resolve the run lock's guaranteed background bump interval (athenaeum#1271, default 30s).

    :class:`athenaeum.storage.runlock.RunLock` starts a daemon thread the moment a
    lock is acquired that refreshes the lockfile's ``heartbeat`` line every
    this-many seconds, independent of whatever the caller's own run loop is
    doing — see that module's "Staleness contract" docstring section for the
    full reasoning (this closes the gap where the ONLY bumps came from
    caller-driven phase/file-boundary ticks, which could go tens of minutes
    between bumps on one long phase even while fully healthy)::

        librarian:
          lock_heartbeat_interval: 30   # seconds

    Precedence: ``ATHENAEUM_LOCK_HEARTBEAT_INTERVAL`` env, then
    ``librarian.lock_heartbeat_interval`` yaml, then ``30.0`` — matching
    :data:`athenaeum.storage.runlock.HEARTBEAT_INTERVAL_SECONDS`, duplicated here as a
    literal rather than imported (this module stays L2 and does not import
    ``athenaeum.storage.runlock`` at module or function scope, mirroring how
    ``resolve_lock_break_stale_after``/``resolve_lock_warn_stale_after`` above
    hardcode their own defaults instead of reaching into ``runlock``). ``bool``
    and non-numeric values fall through to the default. Unlike
    ``lock_break_stale_after``/``lock_warn_stale_after`` there is no
    ``<= 0``-disables convention here — a non-positive value falls back to
    the default instead, so a stray ``0`` in config can never silently turn
    the heartbeat thread off (a live lock should always get one).
    """
    default = 30.0
    value = _env_number("ATHENAEUM_LOCK_HEARTBEAT_INTERVAL", float)
    if value is not None:
        return value if value > 0 else default
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("lock_heartbeat_interval")
            if raw is None or isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if value > 0 else default
    return default


#: Default pending-batch raw-file lease, in seconds (issue athenaeum#1143).
#:
#: 72h. Shorter than the Batch API's 29-day result retention, so a
#: still-collectible batch is always preferred over re-claiming its raw files.
#: Longer than the API's 24h processing ceiling, so a slow batch is not
#: abandoned mid-flight and its intake re-submitted at full price alongside it.
DEFAULT_BATCH_LEASE_SECONDS = 259200.0


def resolve_batch_lease_seconds(config: dict[str, Any] | None) -> float | None:
    """Resolve the pending-batch raw-file lease in seconds (athenaeum#1143, default 72h).

    :func:`athenaeum.batch_state.record_handle` leases the raw files a
    submitted-but-uncollected batch was built from for this many seconds, and
    the entity-phase claim loop skips a leased file until the lease expires —
    so a submit-and-exit run cannot have its own intake rediscovered and
    re-submitted, at full price, by the next run::

        librarian:
          batch_lease_seconds: 259200   # seconds; <= 0 disables leasing

    Precedence: ``ATHENAEUM_BATCH_LEASE_SECONDS`` env, then
    ``librarian.batch_lease_seconds`` yaml, then
    :data:`DEFAULT_BATCH_LEASE_SECONDS` (72h). ``bool`` and non-numeric values
    fall through to the default. A value ``<= 0`` disables leasing entirely
    (returns ``None``) — the explicit operator opt-out, matching the
    ``max_runtime`` escape-hatch convention and mirroring
    :func:`resolve_lock_break_stale_after`'s shape exactly.
    """
    default = DEFAULT_BATCH_LEASE_SECONDS
    value = _env_number("ATHENAEUM_BATCH_LEASE_SECONDS", float)
    if value is not None:
        return value if value > 0 else None
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("batch_lease_seconds")
            if raw is None:
                return default
            if isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if value > 0 else None
    return default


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
    # Issue athenaeum#524 (M2): malformed env values now WARN (via _env_number) instead
    # of silently falling through. The `> 0` rejection is deliberate and kept
    # (a zero/negative byte count must not disable the guardrail), so 0 is NOT
    # authoritative here — unlike the disable-semantics knobs (M1).
    value = _env_number(env_var, int)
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


def resolve_page_warn_bytes(config: dict[str, Any] | None) -> int:
    """Resolve the wiki-page soft-warn size threshold in bytes (issue athenaeum#310).

    Precedence: ``ATHENAEUM_PAGE_WARN_BYTES`` env > ``librarian.page_warn_bytes``
    yaml > ``8192``. A page whose UTF-8 size (frontmatter + body) exceeds this
    is surfaced in ``status`` as a warn-level oversized page — a nudge to split,
    never a block. See :func:`_resolve_positive_int_knob` for the coercion
    contract.

    DEPRECATED (issue athenaeum#2536): the byte vocabulary disagrees with
    the split machinery, which measures BODY chars against
    ``librarian.page_size_threshold_chars`` /
    ``librarian.oversize_hard_ceiling_chars`` and honours ``needs_split``.
    Read ``athenaeum status``'s chars-based page-recompile backlog block
    (``page_recompile`` in ``--json``) instead. ``athenaeum status`` no
    longer prints the ``Oversized pages (warn/flag)`` line or the
    ``pages_warn`` / ``pages_flag`` keys (athenaeum#3378); the nightly run's
    log warning and ``correct-notes`` still read this knob.
    """
    return _resolve_positive_int_knob(config, "page_warn_bytes", "ATHENAEUM_PAGE_WARN_BYTES", 8192)


def resolve_page_flag_bytes(config: dict[str, Any] | None) -> int:
    """Resolve the wiki-page flag-for-split size threshold in bytes (issue athenaeum#310).

    Precedence: ``ATHENAEUM_PAGE_FLAG_BYTES`` env > ``librarian.page_flag_bytes``
    yaml > ``16384``. A page over this is flagged more loudly (and logged during
    ``athenaeum run``) as one that should be broken into linked sub-entities.
    Kept comfortably below the tier-3 merge body cap so flagging precedes any
    hard merge-budget pressure. See :func:`_resolve_positive_int_knob`.

    DEPRECATED (issue athenaeum#2536): the byte vocabulary disagrees with
    the split machinery, which measures BODY chars against
    ``librarian.page_size_threshold_chars`` /
    ``librarian.oversize_hard_ceiling_chars`` and honours ``needs_split``.
    Read ``athenaeum status``'s chars-based page-recompile backlog block
    (``page_recompile`` in ``--json``) instead. ``athenaeum status`` no
    longer prints the ``Oversized pages (warn/flag)`` line or the
    ``pages_warn`` / ``pages_flag`` keys (athenaeum#3378); the nightly run's
    log warning and ``correct-notes`` still read this knob.
    """
    return _resolve_positive_int_knob(config, "page_flag_bytes", "ATHENAEUM_PAGE_FLAG_BYTES", 16384)


def resolve_raw_file_max_bytes(config: dict[str, Any] | None) -> int:
    """Resolve the per-raw-file byte bound in bytes (issue athenaeum#898).

    Precedence: ``ATHENAEUM_RAW_FILE_MAX_BYTES`` env > ``librarian.raw_file_max_bytes``
    yaml > ``5242880`` (5 MiB). Enforced by :attr:`athenaeum.models.RawFile.content`
    — a raw intake file over this is refused BEFORE it is read into memory or
    handed to the classifier (:class:`~athenaeum.models.RawFileTooLargeError`).
    The default sits comfortably below the 9.7MB dry-run artifact that
    motivated this bound (it accounted for 93% of timed entity-phase LLM
    calls for roughly three months) while staying generous for a legitimately
    large note or document dump — ordinary `remember()`-authored intake is KB-
    sized. See :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config, "raw_file_max_bytes", "ATHENAEUM_RAW_FILE_MAX_BYTES", 5 * 1024 * 1024
    )


def resolve_raw_file_max_api_calls(config: dict[str, Any] | None) -> int:
    """Resolve the per-raw-file LLM-call bound (issue athenaeum#898, recalibrated athenaeum#994).

    Precedence: ``ATHENAEUM_RAW_FILE_MAX_API_CALLS`` env >
    ``librarian.raw_file_max_api_calls`` yaml > ``60``. Checked
    INCREMENTALLY by :func:`athenaeum.tiers.tier3_derive_actions`, after each
    entity action a raw file drives, against the running count of LLM calls
    THAT ONE FILE has consumed so far (``usage.api_calls`` before the file
    started vs. now) — see :class:`~athenaeum.models.RawFileOverBudgetError`'s
    docstring for why the check moved from "once, after the whole file" to
    "after every action".

    The original ``8`` default assumed an ordinary file costs roughly 1-3
    calls (tier-2 classify plus one tier-3 action or two). Measured reality
    on the live deployment (2026-08-15/16 nightly logs, api provider) put an
    ordinary file at **20-46 calls** — un-batched ``tier3_derive_actions`` spends one
    call per entity action, and a file with several entities easily clears a
    dozen — so ``8`` sat 3-6x below the median file and rejected normal
    input rather than catching loopers. ``60`` covers the measured
    distribution with headroom while still catching a file whose action set
    genuinely loops. See :func:`_resolve_positive_int_knob` for the coercion
    contract.
    """
    return _resolve_positive_int_knob(
        config, "raw_file_max_api_calls", "ATHENAEUM_RAW_FILE_MAX_API_CALLS", 60
    )


def resolve_raw_file_max_runtime_seconds(config: dict[str, Any] | None) -> int:
    """Resolve the per-raw-file wall-clock bound, in seconds.

    Issue athenaeum#898, recalibrated athenaeum#994.

    Precedence: ``ATHENAEUM_RAW_FILE_MAX_RUNTIME_SECONDS`` env >
    ``librarian.raw_file_max_runtime_seconds`` yaml > ``900``. Checked
    alongside :func:`resolve_raw_file_max_api_calls`, incrementally, after
    each entity action — the wall-clock spent inside ONE file's processing
    so far, compared against this bound.

    The original ``120`` default assumed a single file's tier-2/tier-3
    round trip(s) stayed well under it. Measured reality on the live
    deployment (2026-08-15/16 nightly logs, api provider) put an ordinary
    file at **300-690 seconds** — in line with the same un-batched
    per-action call pattern that drove the call-count recalibration above —
    so ``120`` rejected normal input long before it caught anything
    pathological. ``900`` covers the measured distribution with headroom
    while still catching a file that genuinely hangs or loops. See
    :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config,
        "raw_file_max_runtime_seconds",
        "ATHENAEUM_RAW_FILE_MAX_RUNTIME_SECONDS",
        900,
    )


def resolve_raw_file_llm_calls_chunk_chars(config: dict[str, Any] | None) -> int:
    """Resolve the size step of the size-aware per-file LLM-call bound (athenaeum#2075).

    Precedence: ``ATHENAEUM_RAW_FILE_LLM_CALLS_CHUNK_CHARS`` env >
    ``librarian.raw_file_llm_calls_chunk_chars`` yaml > ``2000``. The per-file
    LLM-call bound is a SIZE proxy, not a failure signal: a large multi-entity
    retro legitimately spends more calls than a one-line note. The effective
    bound for a file is ``base + (len(content) // chunk_chars) *
    raw_file_llm_calls_per_chunk``, where ``base`` is
    ``librarian.raw_file_max_api_calls_by_source[<source>]`` when that source is
    listed, else ``raw_file_max_api_calls`` (see
    :func:`resolve_raw_file_max_api_calls`). Each retry of a quarantined file
    then relaxes the result by ``librarian.quarantine_bound_relax_factor`` (see
    :func:`resolve_quarantine_bound_relax_factor`). See
    :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config,
        "raw_file_llm_calls_chunk_chars",
        "ATHENAEUM_RAW_FILE_LLM_CALLS_CHUNK_CHARS",
        2000,
    )


def resolve_raw_file_llm_calls_per_chunk(config: dict[str, Any] | None) -> int:
    """Resolve the LLM calls allowed per size step (athenaeum#2075).

    Precedence: ``ATHENAEUM_RAW_FILE_LLM_CALLS_PER_CHUNK`` env >
    ``librarian.raw_file_llm_calls_per_chunk`` yaml > ``1``. The call allowance
    added to the per-file bound for every
    ``librarian.raw_file_llm_calls_chunk_chars`` characters of raw content; see
    :func:`resolve_raw_file_llm_calls_chunk_chars` for the formula. To switch
    the size scaling off, set ``raw_file_llm_calls_chunk_chars`` very large.
    See :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config,
        "raw_file_llm_calls_per_chunk",
        "ATHENAEUM_RAW_FILE_LLM_CALLS_PER_CHUNK",
        1,
    )


def resolve_raw_file_max_api_calls_by_source(
    config: dict[str, Any] | None,
) -> dict[str, int]:
    """Resolve the per-source base LLM-call bound overrides (athenaeum#2075).

    Precedence: ``librarian.raw_file_max_api_calls_by_source`` yaml > empty
    (no env var; a mapping does not fit one). A ``source: calls`` mapping, for
    example ``{retros: 120}``: a raw file from a listed source uses that value
    as the BASE of its size-aware LLM-call bound instead of
    ``raw_file_max_api_calls``. Entries that are not a positive int (``bool``,
    zero, negative, non-numeric) are dropped individually.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("raw_file_max_api_calls_by_source")
            if isinstance(raw, dict):
                return {
                    str(k): v
                    for k, v in raw.items()
                    if isinstance(v, int) and not isinstance(v, bool) and v > 0
                }
    return {}


def resolve_quarantine_max_attempts(config: dict[str, Any] | None) -> int:
    """Resolve how many tripped attempts precede a human-parked quarantine (athenaeum#2075).

    Precedence: ``ATHENAEUM_QUARANTINE_MAX_ATTEMPTS`` env >
    ``librarian.quarantine_max_attempts`` yaml > ``3``. A raw file that trips
    its LLM-call or wall-clock bound is retried on the backoff schedule of
    :func:`resolve_quarantine_retry_delays_days`, each retry with the bound
    relaxed one step, and is only quarantined for a human after this many
    tripped attempts. ``1`` restores the old park-on-first-trip behaviour. The
    byte-size bound is deterministic and keeps the plain
    ``librarian.quarantine_threshold`` consecutive-run rule. See
    :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config, "quarantine_max_attempts", "ATHENAEUM_QUARANTINE_MAX_ATTEMPTS", 3
    )


def resolve_quarantine_retry_delays_days(config: dict[str, Any] | None) -> list[int]:
    """Resolve the days to wait after each tripped attempt (athenaeum#2075).

    Precedence: ``ATHENAEUM_QUARANTINE_RETRY_DELAYS_DAYS`` env (comma-separated
    ints) > ``librarian.quarantine_retry_delays_days`` yaml (list of ints) >
    ``[3, 4]``. Entry ``i`` is the wait after tripped attempt ``i + 1`` before
    the next attempt; the last entry repeats when
    ``quarantine_max_attempts`` needs more. The default spreads the default 3
    attempts over seven days. During the wait the file stays in ``raw/`` and is
    skipped by the entity phase without spending an LLM call. Invalid entries
    (non-int, bool, ``< 0``) make the whole value fall through.
    """

    def _valid(seq: Any) -> list[int] | None:
        if not isinstance(seq, (list, tuple)) or not seq:
            return None
        out: list[int] = []
        for v in seq:
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                return None
            out.append(v)
        return out

    env = os.environ.get("ATHENAEUM_QUARANTINE_RETRY_DELAYS_DAYS")
    if env is not None:
        try:
            parsed = _valid([int(p) for p in env.split(",") if p.strip()])
        except ValueError:
            parsed = None
        if parsed is not None:
            return parsed
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            parsed = _valid(cfg.get("quarantine_retry_delays_days"))
            if parsed is not None:
                return parsed
    return [3, 4]


def resolve_quarantine_bound_relax_factor(config: dict[str, Any] | None) -> float:
    """Resolve the per-retry relaxation of the LLM-call and wall-clock bounds (athenaeum#2075).

    Precedence: ``ATHENAEUM_QUARANTINE_BOUND_RELAX_FACTOR`` env >
    ``librarian.quarantine_bound_relax_factor`` yaml > ``1.5``. A file on its
    ``n``-th retry (``n`` = tripped attempts so far) is allowed
    ``factor ** n`` times its normal LLM-call and wall-clock bound. Must be
    ``>= 1.0``; anything lower, non-numeric or ``bool`` falls through.
    """
    value = _env_number("ATHENAEUM_QUARANTINE_BOUND_RELAX_FACTOR", float)
    if value is not None and value >= 1.0:
        return value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("quarantine_bound_relax_factor")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw >= 1.0:
                return float(raw)
    return 1.5


def effective_raw_file_llm_call_limit(
    config: dict[str, Any] | None, *, source: str, chars: int, attempts: int = 0
) -> int:
    """Size-aware LLM-call bound for one raw file (athenaeum#2075 AC1/AC2).

    ``base(source) + (chars // chunk_chars) * per_chunk``, relaxed by
    ``relax_factor ** attempts``. Not a ``resolve_*`` function: it combines
    several documented knobs and takes per-file arguments.
    """
    base = resolve_raw_file_max_api_calls_by_source(config).get(
        source, resolve_raw_file_max_api_calls(config)
    )
    allowance = (max(chars, 0) // resolve_raw_file_llm_calls_chunk_chars(config)) * (
        resolve_raw_file_llm_calls_per_chunk(config)
    )
    factor = resolve_quarantine_bound_relax_factor(config) ** max(attempts, 0)
    return int(math.ceil((base + allowance) * factor))


def effective_raw_file_runtime_limit(
    config: dict[str, Any] | None, *, attempts: int = 0
) -> int:
    """Wall-clock bound for one raw file, relaxed per retry (athenaeum#2075 AC2)."""
    factor = resolve_quarantine_bound_relax_factor(config) ** max(attempts, 0)
    return int(math.ceil(resolve_raw_file_max_runtime_seconds(config) * factor))


def resolve_merge_body_preview_chars(config: dict[str, Any] | None) -> int:
    """Resolve the ``list_pending_merges`` draft-body preview cap (issue athenaeum#431).

    Complements the write-path suppression in :func:`resolve_max_merge_sources`
    (athenaeum#400): that gate keeps a degenerate over-cluster from ever reaching
    ``_pending_merges.md``, but a single legitimate-looking proposal can still
    carry an oversized ``draft_merged_body`` (the withdrawn runaway that
    prompted this issue had a ~878 KB draft). The raw MCP tool returned that
    body in full, unbounded, on every ``list_pending_merges`` call — this caps
    it to a bounded preview by default. The full body stays retrievable via
    ``list_pending_merges(full_body=True)`` for a caller that actually needs it
    (e.g. immediately before ``resolve_merge`` writes it to disk).

    Precedence: ``ATHENAEUM_MERGE_BODY_PREVIEW_CHARS`` env > yaml
    ``librarian.merge_body_preview_chars`` > ``2000``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "merge_body_preview_chars",
        "ATHENAEUM_MERGE_BODY_PREVIEW_CHARS",
        2000,
    )


def resolve_decisions_max_sources_per_merge(config: dict[str, Any] | None) -> int:
    """Resolve the decisions-view per-merge source fan-out cap (issue athenaeum#431).

    The ``decisions`` view (:func:`athenaeum.decisions.merge_to_decision`)
    rendered EVERY source of a pending merge with no cap — a merge proposal
    with a very large source list (or the pathological over-cluster shape
    athenaeum#400 targets on the write path) would blow out a single decision item's
    payload. This bounds the rendered source list to this many entries, with
    the remainder surfaced as an accurate ``sources_omitted`` count rather
    than silently dropped.

    Precedence: ``ATHENAEUM_DECISIONS_MAX_SOURCES_PER_MERGE`` env > yaml
    ``librarian.decisions_max_sources_per_merge`` > ``20``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_max_sources_per_merge",
        "ATHENAEUM_DECISIONS_MAX_SOURCES_PER_MERGE",
        20,
    )


def resolve_decisions_page_limit(config: dict[str, Any] | None) -> int:
    """Resolve the decisions-view MCP read-path page size (issue athenaeum#1431).

    The ``list_pending_decisions`` and ``list_pending_questions`` MCP tools
    returned every pending item in one unbounded JSON array — against the
    live corpus that was 11,355,998 bytes across 8,632 items, which breaks
    the MCP stdio transport (``Connection closed``). This bounds the number
    of top-level items those tools return per call, with the remainder
    reachable via ``offset``/``limit`` paging. It is the sibling cap to
    :func:`resolve_decisions_max_sources_per_merge` (athenaeum#431), which
    bounds the number of sources rendered WITHIN a single merge item; this
    one bounds the number of items in the top-level list.

    Precedence: ``ATHENAEUM_DECISIONS_PAGE_LIMIT`` env > yaml
    ``librarian.decisions_page_limit`` > ``50``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config, "decisions_page_limit", "ATHENAEUM_DECISIONS_PAGE_LIMIT", 50
    )


def resolve_decisions_max_item_context_tokens(config: dict[str, Any] | None) -> int:
    """Resolve the unified decision queue's PER-ITEM context cap (issue athenaeum#717).

    Human decision load is bounded in EFFORT, not count: an items/day budget
    alone is gameable, because batching lets a system size its own items. So
    the queue caps the context a single item may carry — about one screen —
    and :func:`athenaeum.decision_framing.frame_decision` enforces it as the
    queue's single admission gate rather than aspirationally. An item over
    cap is decomposed; one still over cap after decomposition is admitted as
    a scheduled review, never as an oversized item a human is expected to
    answer in a sitting.

    The default is the ~1,500-token one-screen figure the memory-model design
    lock states. Raising it is an operator decision with a measurable cost:
    it directly raises the p95 decision time the queue's own budget
    instrumentation reports.

    Precedence: ``ATHENAEUM_DECISIONS_MAX_ITEM_CONTEXT_TOKENS`` env > yaml
    ``librarian.decisions_max_item_context_tokens`` > ``1500``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_max_item_context_tokens",
        "ATHENAEUM_DECISIONS_MAX_ITEM_CONTEXT_TOKENS",
        1500,
    )


def resolve_decisions_budget_window_days(config: dict[str, Any] | None) -> int:
    """Resolve the decision-budget instrumentation's rolling-window size, in
    days (issue athenaeum#1990).

    The window ``athenaeum decisions budget`` / ``athenaeum status`` average
    items/day and reconstruct the queue-depth trend over. athenaeum#717 states the
    figure as a rolling 30-day mean.

    Precedence: ``ATHENAEUM_DECISIONS_BUDGET_WINDOW_DAYS`` env > yaml
    ``librarian.decisions_budget_window_days`` > ``30``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_budget_window_days",
        "ATHENAEUM_DECISIONS_BUDGET_WINDOW_DAYS",
        30,
    )


def resolve_undo_window_days(config: dict[str, Any] | None) -> int:
    """Resolve the one undo window, in days (issue athenaeum#3617).

    Every Athenaeum undo area reads this single setting; entries in the shared undo
    area (:mod:`athenaeum.storage.undo`) older than it are purged by the nightly run.
    See ``docs/design/undo-window.md``.

    Precedence: ``ATHENAEUM_UNDO_WINDOW_DAYS`` env > yaml
    ``librarian.undo_window_days`` > ``7``. See :func:`_resolve_positive_int_knob`
    for the coercion contract (``bool`` / non-int / ``<= 0`` values fall through to
    the default).
    """
    return _resolve_positive_int_knob(
        config,
        "undo_window_days",
        "ATHENAEUM_UNDO_WINDOW_DAYS",
        7,
    )


def resolve_decisions_budget_items_per_day_max(config: dict[str, Any] | None) -> int:
    """Resolve the decision queue's items/day effort bound (issue athenaeum#1990).

    athenaeum#717 states this bound as <= 20 items/day, averaged over the rolling
    window :func:`resolve_decisions_budget_window_days` resolves. Breaching
    it is reported prominently by ``athenaeum decisions budget`` /
    ``athenaeum status`` rather than silently absorbed.

    Precedence: ``ATHENAEUM_DECISIONS_BUDGET_ITEMS_PER_DAY_MAX`` env > yaml
    ``librarian.decisions_budget_items_per_day_max`` > ``20``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_budget_items_per_day_max",
        "ATHENAEUM_DECISIONS_BUDGET_ITEMS_PER_DAY_MAX",
        20,
    )


#: Per-type daily surfacing caps applied when ``decisions.surface_caps`` does
#: not name the type. Audit items are a sampling exercise, so the prior
#: ruling is three offered per day; every other type is uncapped.
_DEFAULT_DECISIONS_SURFACE_CAPS: dict[str, int] = {"audit": 3}


def resolve_decisions_surface_caps(config: dict[str, Any] | None) -> dict[str, int]:
    """Resolve the digest's per-type daily surfacing caps (issue athenaeum#2529).

    Read from ``decisions.surface_caps``, a mapping of decision item type to
    the number of items of that type the digest will OFFER per day. A cap
    limits what is offered, never what may be answered. Entries override the
    built-in default (``audit: 3``); a type with no entry is uncapped, and
    ``0`` offers none of that type. Non-integer, negative and boolean values
    are ignored (the built-in default for that type applies, if any).
    """
    caps = dict(_DEFAULT_DECISIONS_SURFACE_CAPS)
    if isinstance(config, dict):
        section = config.get("decisions")
        raw = section.get("surface_caps") if isinstance(section, dict) else None
        if isinstance(raw, dict):
            for key, value in raw.items():
                if isinstance(key, str) and isinstance(value, int) and not isinstance(value, bool):
                    if value >= 0:
                        caps[key] = value
    return caps


def resolve_decisions_digest_batch_size(config: dict[str, Any] | None) -> int:
    """Resolve how many items the digest's ``actionable_now`` offers at once (issue athenaeum#2529).

    Read from ``decisions.digest_batch_size``. The default of ``4`` matches
    the most options a single host question prompt can carry. Boolean,
    non-integer and ``<= 0`` values fall through to the default.
    """
    if isinstance(config, dict):
        section = config.get("decisions")
        raw = section.get("digest_batch_size") if isinstance(section, dict) else None
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
    return 4


def resolve_decisions_budget_decision_minutes_p50_max(config: dict[str, Any] | None) -> int:
    """Resolve the decision queue's p50 decision-time effort bound, in
    minutes (issue athenaeum#1990).

    athenaeum#717 states this bound as <= 30 min/day at p50. This metric measures
    QUEUE WAIT TIME (``answered_at`` minus ``raised_at``/``created_at``),
    not the human-effort-per-day athenaeum#717's own prose names — the two are not
    the same measurement, and this issue's PR description states that
    mismatch rather than silently comparing wait time against an effort
    bound. See :func:`athenaeum.metrics.minutes_between`.

    Precedence: ``ATHENAEUM_DECISIONS_BUDGET_DECISION_MINUTES_P50_MAX`` env >
    yaml ``librarian.decisions_budget_decision_minutes_p50_max`` > ``30``.
    See :func:`_resolve_positive_int_knob` for the coercion contract
    (``bool`` / non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_budget_decision_minutes_p50_max",
        "ATHENAEUM_DECISIONS_BUDGET_DECISION_MINUTES_P50_MAX",
        30,
    )


def resolve_decisions_budget_decision_minutes_p95_max(config: dict[str, Any] | None) -> int:
    """Resolve the decision queue's p95 decision-time effort bound, in
    minutes (issue athenaeum#1990).

    athenaeum#717 states this bound as <= 60 min/day at p95 — see
    :func:`resolve_decisions_budget_decision_minutes_p50_max` for the same
    queue-wait-time-vs-effort caveat, which applies identically here.

    Precedence: ``ATHENAEUM_DECISIONS_BUDGET_DECISION_MINUTES_P95_MAX`` env >
    yaml ``librarian.decisions_budget_decision_minutes_p95_max`` > ``60``.
    See :func:`_resolve_positive_int_knob` for the coercion contract
    (``bool`` / non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_budget_decision_minutes_p95_max",
        "ATHENAEUM_DECISIONS_BUDGET_DECISION_MINUTES_P95_MAX",
        60,
    )


def resolve_decisions_budget_item_age_p95_days_max(config: dict[str, Any] | None) -> int:
    """Resolve the decision queue's p95 item-age effort bound, in days
    (issue athenaeum#1990).

    athenaeum#717 states this bound as p95 item age <= 7 days.

    Precedence: ``ATHENAEUM_DECISIONS_BUDGET_ITEM_AGE_P95_DAYS_MAX`` env >
    yaml ``librarian.decisions_budget_item_age_p95_days_max`` > ``7``. See
    :func:`_resolve_positive_int_knob` for the coercion contract (``bool`` /
    non-int / ``<= 0`` values fall through to the default).
    """
    return _resolve_positive_int_knob(
        config,
        "decisions_budget_item_age_p95_days_max",
        "ATHENAEUM_DECISIONS_BUDGET_ITEM_AGE_P95_DAYS_MAX",
        7,
    )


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
    # Issue athenaeum#524 (M2): malformed env values now WARN (via _env_number) instead
    # of silently falling through. The `> 0` rejection is deliberate and kept
    # (a zero/negative ceiling must not silently pin the pass to a no-op), so 0
    # is NOT authoritative here — unlike the disable-semantics knobs (M1).
    value = _env_number(env_var, cast)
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


def resolve_spend_ledger_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve whether the spend ledger is written (env > yaml > True) (athenaeum#378).

    The durable LLM-spend ledger (``~/.cache/athenaeum/spend.jsonl``) is ON by
    default — it is append-only, crash-safe, and records only counts (never
    content or credentials), so the cost is negligible. Precedence:
    ``ATHENAEUM_SPEND_LEDGER_ENABLED`` env > ``spend.ledger_enabled`` yaml >
    ``True``. Any env value other than a falsey token (``0`` / ``false`` /
    ``no`` / ``off``, case-insensitive) is truthy; a non-bool yaml value falls
    through to the default. No seed in ``_DEFAULTS`` (issue athenaeum#231).

    This is a deliberate, kept-configurable default, and turning it off is a
    real tradeoff rather than a free cleanup: ``drain.run_drain``'s MANDATORY
    cumulative dollar ceiling is computed by re-reading this ledger, so
    setting this ``false`` disables the cumulative spend ceilings entirely —
    every run reports its own cost but nothing bounds the running total
    across runs. The only legitimate reason to turn it off is a deployment
    that tracks spend some other way (for example a provider-side budget
    alert) and does not want a second, redundant on-disk ledger. Every per-day
    limit (``spend.max_usd_per_day``, ``spend.max_tokens_per_day``,
    ``spend.max_pct_per_day``) needs the ledger: setting one while this is
    ``false`` is a configuration error at load (athenaeum#3373).
    """
    env_value = env_bool("ATHENAEUM_SPEND_LEDGER_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("spend")
        if isinstance(cfg, dict):
            raw = cfg.get("ledger_enabled")
            if isinstance(raw, bool):
                return raw
    return True


def resolve_push_metrics_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve whether push-precision/coverage instrumentation runs (athenaeum#711).

    ON by default: it is passive measurement — one small append-only JSONL
    row per recall push and per session-end reference determination, both
    under the cache dir, never inside the wiki corpus — and the whole point
    of the v6 memory-model epic's precision baseline is that it starts
    recording BEFORE any later slice changes what recall pushes. Precedence:
    ``ATHENAEUM_PUSH_METRICS_ENABLED`` env > ``push_metrics.enabled`` yaml >
    ``True``. Any env value other than a falsey token (``0`` / ``false`` /
    ``no`` / ``off``, case-insensitive) is truthy; a non-bool yaml value falls
    through to the default. No seed in ``_DEFAULTS`` (issue athenaeum#231) — mirrors
    :func:`resolve_spend_ledger_enabled`'s shape exactly.
    """
    env_value = env_bool("ATHENAEUM_PUSH_METRICS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("push_metrics")
        if isinstance(cfg, dict):
            raw = cfg.get("enabled")
            if isinstance(raw, bool):
                return raw
    return True


def resolve_push_record_query_terms(config: dict[str, Any] | None) -> bool:
    """Resolve whether a push ledger row records its extracted query terms
    and the extractor that produced them (athenaeum#2916).

    ON by default. The ledger otherwise holds only opaque page ids, a query
    hash and token counts; these terms are the one free-text-derived field it
    carries, so the default is a judgement, made for this reason: the terms
    are what separates "the extractor picked the wrong terms" from "ranking
    missed", and a measurement field that is off records nothing until
    someone has already lost the data they needed. The risk is bounded: the
    prompt itself is never stored, only the few short topic terms the
    extractor derived from it (at most 12, each cut to 64 characters), in the
    same local cache-dir ledger as the pushed-page ids, which never enters
    the wiki corpus. A deployment that treats a topic word as sensitive
    should set this ``false``: new rows then carry neither field. Precedence:
    ``ATHENAEUM_PUSH_RECORD_QUERY_TERMS`` env >
    ``push_metrics.record_query_terms`` yaml > ``True``. Any env value other
    than a falsey token (``0`` / ``false`` / ``no`` / ``off``,
    case-insensitive) is truthy; a non-bool yaml value falls through to the
    default. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    env_value = env_bool("ATHENAEUM_PUSH_RECORD_QUERY_TERMS", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("push_metrics")
        if isinstance(cfg, dict):
            raw = cfg.get("record_query_terms")
            if isinstance(raw, bool):
                return raw
    return True


#: Values :func:`resolve_drop_action` accepts for ``librarian.drop_action``
#: (issue athenaeum#2609).
VALID_DROP_ACTIONS = ("delete", "quarantine")


def resolve_drop_log(config: dict[str, Any] | None) -> bool:
    """Resolve the drop-ledger off switch (issue athenaeum#2609).

    Every raw file the entity loop consumes without creating or updating
    anything (a Tier-2 classify response that dropped every entity, an
    observation-filter-shaped empty classify, a never-ingest refusal, or any
    other all-skip outcome) gets one row in the drop ledger
    (:mod:`athenaeum.drops`) by default — ON, because a silent drop with no
    record at all is exactly the gap this issue closes. Precedence:
    ``ATHENAEUM_DROP_LOG`` env > ``librarian.drop_log`` yaml > ``True``. Any
    env value other than a falsey token (``0`` / ``false`` / ``no`` / ``off``,
    case-insensitive) is truthy; a non-bool yaml value falls through to the
    default. No seed in ``_DEFAULTS`` (issue athenaeum#231).

    When this resolves ``False``, the entity loop writes NO drop rows at
    all this run, and the run summary's ``drops=`` token renders the literal
    ``disabled`` instead of a count (see
    :func:`athenaeum.librarian._render_run_summary`'s entity-phase fields) —
    deliberately never ``drops=0``, which would read as "nothing was
    dropped" rather than "nobody was watching".
    """
    env_value = env_bool("ATHENAEUM_DROP_LOG", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("drop_log")
            if isinstance(raw, bool):
                return raw
    return True


def resolve_drop_action(config: dict[str, Any] | None) -> str:
    """Resolve what happens to a dropped raw file's bytes on disk (issue
    athenaeum#2609) from ``librarian.drop_action``.

    One of :data:`VALID_DROP_ACTIONS`: ``"delete"`` (today's behaviour, and
    the DEFAULT — unlinked exactly as before this issue) or ``"quarantine"``
    (copied into the shared undo area before the raw file is removed, so the
    whole file — not just the drop ledger's capped excerpt — survives for
    ``athenaeum drops restore`` to recover within the undo window,
    ``librarian.undo_window_days``; after it, recovery is through the storage
    medium). This key does not
    change WHETHER a drop ledger row is written — only what happens to the
    file; see :func:`resolve_drop_log` for the separate off switch.

    No env override (only the off switch above gets one; this is a local
    disk-hygiene choice an operator makes once, not something a CI/cron
    invocation needs to flip per-run). A non-string or out-of-vocabulary
    yaml value RAISES :class:`ValueError` rather than silently falling back
    — mirroring :func:`resolve_screening`'s posture for its own closed
    ``action`` vocabulary — so a typo'd ``librarian.drop_action: qurantine``
    is loud, not a silent no-op that only surfaces the next time something
    needs restoring. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("drop_action")
            if isinstance(raw, str) and raw.strip():
                candidate = raw.strip().lower()
                if candidate not in VALID_DROP_ACTIONS:
                    raise ValueError(
                        f"librarian.drop_action={raw!r} is invalid; expected "
                        f"one of {VALID_DROP_ACTIONS}."
                    )
                return candidate
    return "delete"


def resolve_push_token_budget(config: dict[str, Any] | None) -> int:
    """Resolve the unprompted push budget in tokens-per-turn (issue athenaeum#718).

    The one documented dial for how much recall pushes into a turn
    unprompted — deliberately "the entire expensive-and-noisy dial" per
    that issue's AC. Enforced at
    :func:`athenaeum.mcp_server._recall_via_backend`'s ``unprompted=True``
    path: hits are greedily packed, in their existing relevance order,
    while the running token total (:func:`athenaeum.push_metrics.estimate_tokens`)
    stays within this budget — a hit that would exceed it is skipped, never
    truncated. (Issue athenaeum#1353 removed the retrieval-cost-tier
    restriction and coordinate-fit re-ranking that used to sit in front of
    this budget check, and issue athenaeum#1514 retired the tier vocabulary
    itself — selection lives in :func:`athenaeum.context._apply_budget` and
    in the per-turn recall hook.)

    Precedence: ``ATHENAEUM_PUSH_TOKEN_BUDGET`` env > ``push_budget.tokens_per_turn``
    yaml > ``1200``. A malformed env value WARNs and falls through (see
    :func:`_env_number`); a non-int / ``<= 0`` yaml value falls through to
    the default. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    value = _env_number("ATHENAEUM_PUSH_TOKEN_BUDGET", int)
    if value is not None and value > 0:
        return value
    if isinstance(config, dict):
        cfg = config.get("push_budget")
        if isinstance(cfg, dict):
            raw = cfg.get("tokens_per_turn")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
    return 1200


def resolve_recall_sub_pages_cap(config: dict[str, Any] | None) -> int:
    """Resolve how many of a parent hit's sub-pages ``recall`` names on its
    ``**Sub-pages:**`` line before folding the rest into a remainder count
    (issue athenaeum#2538).

    Precedence: ``ATHENAEUM_RECALL_SUB_PAGES_CAP`` env > ``recall.sub_pages_cap``
    yaml > ``5``. A malformed env value WARNs and falls through (see
    :func:`_env_number`); a non-int / ``<= 0`` yaml value falls through to
    the default. No seed in ``_DEFAULTS`` (issue athenaeum#231). The cap is
    applied AFTER the same audience/policy filter the hit itself passed
    through (:func:`athenaeum.mcp_server._render_relation_lines`) — a
    sub-page the caller may not see is excluded before this cap, and
    therefore before the remainder count, ever sees it.
    """
    value = _env_number("ATHENAEUM_RECALL_SUB_PAGES_CAP", int)
    if value is not None and value > 0:
        return value
    if isinstance(config, dict):
        cfg = config.get("recall")
        if isinstance(cfg, dict):
            raw = cfg.get("sub_pages_cap")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
    return 5


# Issue athenaeum#1783: the push-path relevance-bounded cap's hard CEILING --
# the most hits the UserPromptSubmit hook emits after the configured
# relevance floor has already narrowed the candidates (``resolve_recall_
# relevance_floor`` above; the ceiling and the floor are independent knobs,
# never conflated). DERIVED, never hand-picked (operator ruling on
# athenaeum#1736, 2026-09-17: "the cap is not a human decision, it falls out
# of the evals") -- ``tests/test_recall_cap.py`` parses
# ``tests/evals/data/corpus/probes/probes.yaml`` directly and asserts this
# constant equals ``max(len(expected_uids))`` over the probes whose
# ``probe_class`` is ``aggregation`` (today: 7, over three probes sized 6/7/7
# -- see that file's "aggregation" section). A second test in the same module
# parses the hook's own fallback literal and asserts it equals this same
# value. Neither test may hardcode the number 7 -- see
# ``docs/design/recall-architecture.md``'s "Push-token budget" section for
# why a hard top-k cap cannot return a set this size in one call, which is
# exactly the class this ceiling is sized against.
RECALL_CAP_CEILING_DEFAULT = 7


def resolve_recall_cap_ceiling(config: dict[str, Any] | None) -> int:
    """Resolve the push-path relevance-bounded cap's ceiling (issue athenaeum#1783).

    Precedence: ``ATHENAEUM_RECALL_CAP_CEILING`` env > ``recall.cap.ceiling``
    yaml > :data:`RECALL_CAP_CEILING_DEFAULT`, mirroring
    :func:`resolve_push_token_budget`'s own env > yaml > default shape. A
    malformed env value WARNs and falls through (see :func:`_env_number`); a
    non-int / ``<= 0`` yaml value falls through to the default. YAML shape::

        recall:
          cap:
            ceiling: 7

    This is the PUSH-PATH ceiling only -- an explicit ``recall`` MCP call
    keeps passing its own ``top_k`` (default 5, unaffected by this
    resolver) as the cap function's limit; see
    :func:`athenaeum.search.apply_relevance_cap`'s docstring for the shared
    mechanism both callers use.
    """
    value = _env_number("ATHENAEUM_RECALL_CAP_CEILING", int)
    if value is not None and value > 0:
        return value
    if isinstance(config, dict):
        recall_cfg = config.get("recall")
        if isinstance(recall_cfg, dict):
            cap_cfg = recall_cfg.get("cap")
            if isinstance(cap_cfg, dict):
                raw = cap_cfg.get("ceiling")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return RECALL_CAP_CEILING_DEFAULT


#: Issue athenaeum#3032: how many characters of the top hit's matching passage
#: the per-turn push carries under its bullets. 600 is the excerpt length the
#: athenaeum#3061 measurement ran (``docs/measurements/native-baseline-models-2026-11-21.md``
#: section 5, arm PE): same correctness as the bare breadcrumb, about 11-13%
#: lower cost per correct answer.
PUSH_EXCERPT_CHARS_DEFAULT = 600

#: Upper bound on :func:`resolve_push_excerpt_chars`. An override above it is
#: clamped, never honoured: the excerpt is a pointer into one page, not a copy
#: of it, and the push-token budget and the host's hook output cap still bound
#: what is actually rendered (:func:`athenaeum.context.build_context`).
PUSH_EXCERPT_CHARS_MAX = 2000


def resolve_push_excerpt_chars(config: dict[str, Any] | None) -> int:
    """Resolve the per-turn push's top-hit excerpt length in characters
    (issue athenaeum#3032).

    Precedence: ``ATHENAEUM_PUSH_EXCERPT_CHARS`` env > ``recall.push_excerpt_chars``
    yaml > :data:`PUSH_EXCERPT_CHARS_DEFAULT`. ``0`` turns the excerpt off
    (the push is then the bare breadcrumb it was before), and is honoured from
    either source. A negative or malformed env value WARNs or falls through
    (see :func:`_env_number`); a non-int / negative yaml value falls through to
    the default. A value above :data:`PUSH_EXCERPT_CHARS_MAX` is clamped to it.
    YAML shape::

        recall:
          push_excerpt_chars: 600
    """
    value = _env_number("ATHENAEUM_PUSH_EXCERPT_CHARS", int)
    if value is not None and value >= 0:
        return min(value, PUSH_EXCERPT_CHARS_MAX)
    if isinstance(config, dict):
        recall_cfg = config.get("recall")
        if isinstance(recall_cfg, dict):
            raw = recall_cfg.get("push_excerpt_chars")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                return min(raw, PUSH_EXCERPT_CHARS_MAX)
    return PUSH_EXCERPT_CHARS_DEFAULT


#: Default for :func:`resolve_push_context_carryover` (issue athenaeum#3105).
#: ON, because the athenaeum#3104 measurement recommends building the
#: previous-turn arm ungated: pooled strict push coverage +.043 [.016, .074]
#: over 202 tasks, for about +450 extractor input tokens per turn.
PUSH_CONTEXT_CARRYOVER_DEFAULT = True


def resolve_push_context_carryover(config: dict[str, Any] | None) -> bool:
    """Resolve whether the per-turn push carries the previous turn into topic
    extraction (issue athenaeum#3105).

    When on, the per-turn hook reads the previous user message and the end of
    the assistant's last reply from the session transcript and gives them to
    the topic extractor together with the new prompt, and a prompt under 8
    characters gets a search when such a previous turn exists. When off, the
    extractor sees the new prompt alone and short prompts are skipped, exactly
    as before this switch existed.

    Precedence: ``ATHENAEUM_PUSH_CONTEXT_CARRYOVER`` env (``1``/``true``/
    ``yes``/``on`` enable, any other value disables, case-insensitive) >
    ``recall.push_context_carryover`` yaml (a bool; anything else falls
    through) > :data:`PUSH_CONTEXT_CARRYOVER_DEFAULT`. YAML shape::

        recall:
          push_context_carryover: true

    The ``athenaeum-claude-hook`` adapter resolves this with no yaml config,
    so for the hook set the environment variable, in the hook's environment
    or in the hook cache's ``config.env`` (which the adapter loads).
    """
    env_value = env_bool("ATHENAEUM_PUSH_CONTEXT_CARRYOVER", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        recall_cfg = config.get("recall")
        if isinstance(recall_cfg, dict):
            raw = recall_cfg.get("push_context_carryover")
            if isinstance(raw, bool):
                return raw
    return PUSH_CONTEXT_CARRYOVER_DEFAULT


# Issue athenaeum#2204: the SHARED foreground time budget (whole seconds) for
# every shipped Claude Code hook that still does synchronous work in its own
# critical path -- today that is `session-start-recall.sh`'s cheap residual
# foreground steps (config read, FTS5 build, stopword/overflow-template
# caching) and the packaged `athenaeum-claude-hook` adapter's single
# `build_context_for_turn` call. ONE shared default, not a per-hook table:
# the formerly-slow, formerly-foreground work each hook used to do in its own
# critical path -- the `op read` credential fetch and the vector index
# rebuild -- is now a detached background job behind a lock (see
# `session-start-recall.sh`'s "Background build" section), so the foreground
# work remaining in EITHER hook is uniformly cheap and a single number serves
# both without per-hook tuning. 10s leaves real headroom under the shipped
# `settings-snippet.json` SessionStart timeout (60, matching this script's
# own header recommendation -- AC5) and the UserPromptSubmit timeout (see
# that file) -- the budget exists to bound the *residual* foreground work,
# not to schedule the slow work itself.
HOOK_BUDGET_SECONDS_DEFAULT = 10


def resolve_hook_budget_seconds(config: dict[str, Any] | None) -> int:
    """Resolve the shared foreground time budget for a shipped Claude Code
    hook, in whole seconds (issue athenaeum#2204).

    Precedence: ``ATHENAEUM_HOOK_BUDGET_SECONDS`` env >
    :data:`HOOK_BUDGET_SECONDS_DEFAULT`. Env-only -- no yaml key (see
    ``resolve_hook_budget_seconds`` in ``scripts/gen_config_reference.py``'s
    ``_YAML_PATH_DECLARED``, ``None`` = genuinely no yaml key) -- because the
    value must be readable from a bare shell hook with no guaranteed
    python/yaml-parse path (``session-start-recall.sh`` already falls back to
    a yaml-less bash parser when the python config read fails), the same
    reasoning :func:`resolve_reasoning_tier_any_screen_enabled` documents for
    its own env-only knob. A malformed or non-positive env value WARNs (see
    :func:`_env_number`) and falls back to the default.

    ``session-start-recall.sh`` mirrors this exact precedence in bash (its
    own ``HOOK_BUDGET_SECONDS`` local, with the identical fallback literal)
    so the shell hook never needs a python call just to learn its own
    budget; ``tests/test_hook_budget_2204.py`` pins the two literals equal.
    The packaged ``athenaeum-claude-hook`` adapter
    (:mod:`athenaeum.claude_code_adapter`) calls this resolver directly
    (it already imports :mod:`athenaeum.config`) -- one variable, one
    resolver, read by both paths, per this issue's explicit ruling that two
    independently-tuned budgets would be a second thing to keep in sync.
    """
    value = _env_number("ATHENAEUM_HOOK_BUDGET_SECONDS", int)
    if value is not None and value > 0:
        return value
    return HOOK_BUDGET_SECONDS_DEFAULT


# Issue athenaeum#1492 -- kept as a tight, self-contained block (this dispatch's
# other lane, athenaeum#1418, is the primary editor of the rest of this module):
# the relevance-floor MECHANISM only. Selecting a production threshold is
# explicitly out of scope for athenaeum#1492 ("ships INACTIVE" is the acceptance
# criterion) and is deferred to a follow-up.
_RECALL_FLOOR_ENV: dict[tuple[str, bool], str] = {
    ("fts5", False): "ATHENAEUM_RECALL_MIN_SCORE_FTS5",
    ("keyword", False): "ATHENAEUM_RECALL_MIN_SCORE_KEYWORD",
    ("fts5", True): "ATHENAEUM_RECALL_PUSH_MIN_SCORE_FTS5",
    ("keyword", True): "ATHENAEUM_RECALL_PUSH_MIN_SCORE_KEYWORD",
}


def resolve_recall_relevance_floor(
    config: dict[str, Any] | None,
    backend_name: str,
    *,
    unprompted: bool = False,
) -> float | None:
    """Resolve the recall relevance floor for one (backend, call path) (athenaeum#1492).

    ``None`` — the value at every precedence level, for every backend and
    both call paths, until an operator opts in — means NO FLOOR: today's
    behavior, unchanged. That is the acceptance criterion this function
    exists to satisfy: merging it changes no existing recall output.

    This is the MECHANISM, not the tuning. Two of the issue's four open
    design questions are settled here at the mechanism-SHAPE level (not the
    value level), and recorded rather than left ambiguous:

    * absolute vs. relative-to-the-result-set threshold -> ABSOLUTE. Each
      hit's own score is compared against a fixed configured number.
    * per-backend vs. one normalized cross-backend confidence -> PER-BACKEND.
      FTS5's ``rank`` and the keyword scorer's additive score are different
      scales with different "better" directions (see
      :func:`athenaeum.search.meets_relevance_floor`), so this resolves and
      compares in each backend's own units rather than inventing a
      normalization this issue does not scope. A normalized layer could
      still be built on top later without reshaping this resolver.

    The other two open questions are genuinely NOT decided here: whether the
    push path should in practice be set stricter than explicit recall (this
    function only makes that independently *settable* via ``unprompted``,
    AC3 — it expresses no opinion on which, if either, should be stricter),
    and whether a below-floor hit should be suppressed or surfaced as
    low-confidence (:func:`athenaeum.search.meets_relevance_floor` only
    supports suppression — marking is a rendering decision for the
    follow-up).

    Precedence per (backend, path): env var > ``recall.relevance_floor``
    yaml > ``None``. Vars: ``ATHENAEUM_RECALL_MIN_SCORE_FTS5`` /
    ``ATHENAEUM_RECALL_MIN_SCORE_KEYWORD`` for an explicit ``recall_search``
    call; ``ATHENAEUM_RECALL_PUSH_MIN_SCORE_FTS5`` /
    ``ATHENAEUM_RECALL_PUSH_MIN_SCORE_KEYWORD`` for the ``unprompted=True``
    push path. YAML shape::

        recall:
          relevance_floor:
            fts5: -6.0
            keyword: 12.0
            push:
              fts5: -3.0
              keyword: 20.0

    ``"vector"`` (athenaeum#1571) is in the allowlist too, YAML-only: unlike
    ``fts5``/``keyword``, it has no corresponding entry in
    ``_RECALL_FLOOR_ENV`` (adding a vector-suffixed env var pair is not in
    athenaeum#1571's scope), so a vector floor can only be set via
    ``recall.relevance_floor.vector`` / ``...push.vector`` in yaml -- the
    env-var precedence step below is simply a no-op for it. gate 2, the
    comparison DIRECTION for a vector floor once resolved, is
    :func:`athenaeum.search.meets_relevance_floor`,
    not this function.

    A genuinely unrecognized ``backend_name`` (anything other than
    ``"fts5"``, ``"keyword"``, or ``"vector"``) always resolves to ``None``:
    no floor is applied regardless of config. A malformed env value WARNs
    and falls through to yaml/default (see :func:`_env_number`); a
    non-numeric yaml value is ignored the same way.
    """
    if backend_name not in ("fts5", "keyword", "vector"):
        return None
    env_name = _RECALL_FLOOR_ENV.get((backend_name, unprompted))
    if env_name is not None:
        env_value = _env_number(env_name, float)
        if env_value is not None:
            return env_value
    if isinstance(config, dict):
        recall_cfg = config.get("recall")
        if isinstance(recall_cfg, dict):
            floor_cfg = recall_cfg.get("relevance_floor")
            if isinstance(floor_cfg, dict):
                scope_cfg: object = floor_cfg
                if unprompted:
                    scope_cfg = floor_cfg.get("push")
                if isinstance(scope_cfg, dict):
                    raw = scope_cfg.get(backend_name)
                    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                        return float(raw)
    return None


# Issue athenaeum#1825: re-pinned default, operator ruling on issue athenaeum#1736
# (2026-09-18) -- see docs/design/native-memory-baseline.md Section 7 for the
# measured basis. The docstring below is pulled verbatim into the GENERATED
# docs/reference/configuration.md by scripts/gen_config_reference.py, which
# strips every ``athenaeum#N`` token from it -- kept issue-ref-free here so the
# stripped prose still reads as complete sentences.
def resolve_search_backend(config: dict[str, Any] | None) -> str:
    """Resolve ``search_backend`` -- which backend answers a recall query.

    ``"vector"`` is the shipped default: hybrid semantic search (chromadb
    local embeddings) fused with FTS5 via reciprocal rank fusion, on by
    default -- see :func:`resolve_recall_hybrid` for that opt-out knob.
    ``"fts5"`` (SQLite FTS5, BM25 ranking, no extra dependencies) is the
    opt-out: set ``search_backend: fts5`` in the yaml config to use it
    exclusively. ``"keyword"`` (scan-on-query, zero setup) is also a valid
    value but has no dedicated resolver of its own -- callers compare this
    resolver's return value directly against the three recognized names.

    When ``"vector"`` is configured but chromadb (the ``[vector]`` extra) is
    not installed, :meth:`athenaeum.search.VectorBackend.query` degrades to
    the ``fts5`` backend for that call with one logged warning and no
    traceback -- this resolver itself reports only the CONFIGURED backend
    name, not the one that actually answered a given call.

    Precedence: yaml ``search_backend`` > code default (``"vector"``). No
    dedicated environment variable.
    """
    if config is not None:
        raw = config.get("search_backend")
        if isinstance(raw, str) and raw:
            return raw
    return str(_DEFAULTS["search_backend"])


def resolve_recall_hybrid(config: dict[str, Any] | None) -> bool:
    """Resolve ``recall.hybrid`` -- the vector-backend RRF fusion opt-out (athenaeum#1792).

    DEFAULT ON. This is the opt-OUT knob for the reciprocal-rank-fusion
    hybrid the vector dispatch path in the ``recall_search`` MCP tool
    applies by construction: fetch a second ranked list from the FTS5
    backend over the same index root, apply each backend's OWN relevance
    floor (see ``resolve_recall_relevance_floor`` and the per-backend
    direction ``meets_relevance_floor`` keeps intact) to its own list
    BEFORE fusion, then combine via reciprocal rank fusion (``k=60``) and
    truncate to ``top_k`` -- never applying a floor to the fused score
    itself. See ``recall_search``'s hybrid block for the mechanics, and see
    the athenaeum#1792 PR body for why RRF (rank-based, so it needs no
    cross-backend score normalisation) was chosen over a proper-noun boost.

    Only the ``vector`` dispatch path ever calls this. The ``fts5`` and
    ``keyword`` paths do not consult it at all -- "default off for fts5" is
    true by construction, not by a stored default here, which is what keeps
    every fts5-only caller (including the offline recall-covers-grep eval's
    fts5 half) byte-identical to before this issue.

    SIDE EFFECT WORTH NAMING (issue athenaeum#1792 review): with this on
    (the default), a ``vector``-backend call now ALSO resolves and applies
    ``recall.relevance_floor.fts5`` (and its ``push.fts5`` sibling for the
    unprompted path) to the FTS5 side list it fuses in, even though the
    caller never selected ``fts5`` as its own backend. An operator who
    configures an fts5 floor for the fts5 dispatch path only, without
    realizing a vector call now reads it too, would see that floor start
    influencing vector recall output the moment this knob is on (which it
    is, by default). Setting ``recall.hybrid: false`` is the way to opt a
    deployment back out of that coupling, in addition to opting out of
    fusion itself.

    ``recall.hybrid`` accepts TWO yaml shapes, both read here: a plain
    ``bool`` (the original shape), or a dict whose own ``enabled`` key is
    the bool (the shape :func:`resolve_recall_hybrid_fts5_weight`'s
    ``fts5_weight`` sibling key lives under) -- a dict with no ``enabled``
    key present is treated as opted-in (``True``), so adding
    ``fts5_weight:`` alone, without also repeating ``enabled: true``, does
    not silently turn hybrid off.

    Precedence: ``ATHENAEUM_RECALL_HYBRID`` env (``1``/``true``/``yes``/``on``,
    case-insensitive, and their negations for false) > ``recall.hybrid``
    yaml (``bool``, or ``dict`` with an ``enabled`` key) > default ``True``.
    No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    env_value = env_bool("ATHENAEUM_RECALL_HYBRID", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("recall")
        if isinstance(cfg, dict):
            raw = cfg.get("hybrid")
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, dict):
                enabled = raw.get("enabled")
                if isinstance(enabled, bool):
                    return enabled
                return True
    return True


#: Defaults for the three ``recall.hybrid`` fusion knobs (issue
#: athenaeum#1800 / athenaeum#1789). Defined HERE, not in
#: :mod:`athenaeum.search`, because config is the lower layer: the search
#: module aliases these as its ``_DEFAULT_HYBRID_*`` names and carries the
#: measurement notes explaining why each value was chosen.
#:
#: ``RECALL_HYBRID_GUARD_RANK_DEFAULT`` is ``1``, not the RRF-unguarded
#: ``0`` -- the athenaeum#1800 re-sweep on the REAL embedder (the earlier
#: value was picked on a mismatched stand-in/real-model instrument; see
#: that issue) found ``guard_rank=1`` strictly reduces real-model failures
#: (6 -> 5) with no regression on any other real-model-passing case.
#: Re-measured on the athenaeum#1851-corrected, fully-offline default
#: instrument (``scale_fixture``'s vector index build previously used the
#: REAL model, hiding this knob's effect on the default suite entirely):
#: ``guard_rank=1`` still wins on failure count alone (6 vs 7 at
#: ``guard_rank=0``), but it is NOT a no-op there -- it clears
#: ``medium/portal_design_reviewer`` and ``medium/spend_approver_named``
#: while newly failing ``medium/regional_office_onboarding_lesson``. See
#: ``docs/measurements/recall-hybrid-fusion-sweep.md`` for the full
#: accounting, including the rest of the swept grid.
#: The other two knobs stay at their pre-athenaeum#1800 no-op defaults --
#: the re-sweep found no eligible combination that improved on them.
RECALL_HYBRID_FTS5_WEIGHT_DEFAULT = 1.0
RECALL_HYBRID_GUARD_RANK_DEFAULT = 1
RECALL_HYBRID_K_DEFAULT = 60


def resolve_recall_hybrid_fts5_weight(config: dict[str, Any] | None) -> float:
    """Resolve ``recall.hybrid.fts5_weight`` (issue athenaeum#1800 / athenaeum#1789).

    The FTS5 (``secondary``) list's weight in
    :func:`athenaeum.search.reciprocal_rank_fusion`'s hybrid dispatch --
    an independent lever investigated for the cross-lane regression
    athenaeum#1789's FTS5 body-indexing PR exposed, and MEASURED NOT TO FIX
    IT without breaking far more than it fixed (see that function's own
    docstring and :data:`athenaeum.config.RECALL_HYBRID_FTS5_WEIGHT_DEFAULT`'s
    own comment for the swept values). Only meaningful when
    :func:`resolve_recall_hybrid` is on -- resolved and read from the SAME
    nesting.

    Default :data:`athenaeum.config.RECALL_HYBRID_FTS5_WEIGHT_DEFAULT` (``1.0``,
    a no-op) -- see that constant's own comment for the sweep: any value
    below ``1.0`` in a ``{0.9, 0.8, 0.7, 0.6, 0.5, 0.4}`` sweep produced the
    IDENTICAL 32-failure set (28 new regressions beyond the four this issue
    targets, none of the four actually fixed) -- a uniform down-weight
    breaks the many cases that rely on a full-weight secondary-only rescue
    (the athenaeum#1792 mechanism this whole feature exists for) long before
    it weakens the specific moderately-ranked-both-list hits causing the
    four regressions.

    Re-swept directly on the real embedder for issue athenaeum#1800 (the
    stand-in sweep above predates a real-model measurement existing at
    all): at the now-shipped ``guard_rank=1``, every ``fts5_weight`` in the
    issue's grid (``{0.5, 0.75, 1.0, 1.5, 2.0, 3.0}``) produced the SAME
    real-model failure count -- this knob changes nothing at any swept
    value once ``guard_rank`` is at its own winning default, so it stays at
    ``1.0`` (closest to the tie-break's identity value) rather than moved.
    See ``docs/measurements/recall-hybrid-fusion-sweep.md`` for the full
    96-combination table.

    Precedence: ``ATHENAEUM_RECALL_HYBRID_FTS5_WEIGHT`` env (any float) >
    ``recall.hybrid.fts5_weight`` yaml (only read when ``recall.hybrid`` is
    the dict shape -- the plain-``bool`` shape has no sibling key to read
    from) > the search-module default. A malformed env value WARNs and
    falls through (see :func:`_env_number`); a non-numeric or out-of-range
    (``< 0`` or ``> 1``) yaml value is ignored the same way -- a weight
    outside ``[0, 1]`` would either invert the intended "at most as strong
    as primary" relationship or make the secondary list actively
    subtractive, neither of which this knob is meant to express.
    """
    env_value = _env_number("ATHENAEUM_RECALL_HYBRID_FTS5_WEIGHT", float)
    if env_value is not None and 0.0 <= env_value <= 1.0:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("recall")
        if isinstance(cfg, dict):
            raw = cfg.get("hybrid")
            if isinstance(raw, dict):
                weight = raw.get("fts5_weight")
                if (
                    isinstance(weight, (int, float))
                    and not isinstance(weight, bool)
                    and 0.0 <= weight <= 1.0
                ):
                    return float(weight)
    return RECALL_HYBRID_FTS5_WEIGHT_DEFAULT


def resolve_recall_hybrid_guard_rank(config: dict[str, Any] | None) -> int:
    """Resolve ``recall.hybrid.guard_rank`` (issue athenaeum#1800 / athenaeum#1789).

    The rank-guard threshold :func:`athenaeum.search.reciprocal_rank_fusion`'s
    hybrid dispatch passes as ``guard_rank`` -- an independent lever
    investigated for the cross-lane regression athenaeum#1789's FTS5
    body-indexing PR exposed, and MEASURED NOT TO FIX IT (see that
    function's own docstring, and :data:`athenaeum.config.RECALL_HYBRID_GUARD_RANK_DEFAULT`'s
    own comment, for the swept values and why). A hit present in only ONE
    of the vector/fts5 lists, ranked at or better than this threshold
    WITHIN that list, cannot be crowded out of the fused result by a hit
    both lists agree on only moderately.

    Default :data:`athenaeum.config.RECALL_HYBRID_GUARD_RANK_DEFAULT` (``1``,
    issue athenaeum#1800) -- superseding the earlier ``0`` (OFF) default,
    which was picked on a mismatched stand-in/real-model instrument (see
    that issue's Motivation). Re-swept directly on the real embedder:
    ``guard_rank=1`` strictly reduces real-model failures relative to fully
    unguarded fusion, with no regression on any real-model case that
    previously passed. The original "no movement in the default (offline
    stand-in) selection's pass/xfail set" claim does NOT hold on the
    athenaeum#1851-corrected default instrument: re-measured directly,
    ``guard_rank=1`` still wins on failure count (6 vs 7 at
    ``guard_rank=0``) but changes WHICH cells fail -- see
    :data:`athenaeum.config.RECALL_HYBRID_GUARD_RANK_DEFAULT`'s own comment
    and the committed sweep (``docs/measurements/
    recall-hybrid-fusion-sweep.md``) for the winner-selection detail.
    Values above ``1`` were re-measured on the real embedder too (the
    issue's own swept grid, ``{0, 1, 2, 3}``) and regress: ``guard_rank=2``
    or ``3`` newly crowds out the ``person_not_repo`` disambiguation guard
    at BOTH scales (ineligible under winner rule (a)) -- the same
    protect-too-much failure mode the athenaeum#1789 cross-lane-regression
    sweep found on the stand-in, now reproduced directly on the real
    model.

    Precedence: ``ATHENAEUM_RECALL_HYBRID_GUARD_RANK`` env (a non-negative
    int; ``0`` explicitly disables guarding) > ``recall.hybrid.guard_rank``
    yaml (only read when ``recall.hybrid`` is the dict shape) > the
    search-module default. A malformed env value WARNs and falls through
    (see :func:`_env_number`); a non-int or negative yaml value is ignored
    the same way.
    """
    env_value = _env_number("ATHENAEUM_RECALL_HYBRID_GUARD_RANK", int)
    if env_value is not None and env_value >= 0:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("recall")
        if isinstance(cfg, dict):
            raw = cfg.get("hybrid")
            if isinstance(raw, dict):
                guard = raw.get("guard_rank")
                if isinstance(guard, int) and not isinstance(guard, bool) and guard >= 0:
                    return guard
    return RECALL_HYBRID_GUARD_RANK_DEFAULT


def resolve_recall_hybrid_k(config: dict[str, Any] | None) -> int:
    """Resolve ``recall.hybrid.k`` (issue athenaeum#1800 / athenaeum#1789).

    The RRF constant :func:`athenaeum.search.reciprocal_rank_fusion`'s
    hybrid dispatch passes as ``k`` -- an independent lever investigated
    for the cross-lane regression athenaeum#1789's FTS5 body-indexing PR
    exposed, alongside ``fts5_weight`` down-weighting and rank-guarding
    (see :func:`athenaeum.search.reciprocal_rank_fusion`'s own docstring
    for the full mechanism and the swept values). A smaller ``k`` sharpens
    rank discrimination within each list -- at the extreme (``k=1``) this
    fixed ONE of the four regressions (``core/person_not_repo``'s guard)
    but not the other three, and introduced common exact-score ties
    decided by dict-insertion order rather than genuine relevance --
    measurably not a safe default.

    Default :data:`athenaeum.config.RECALL_HYBRID_K_DEFAULT` (``60``, matching
    :func:`athenaeum.search.reciprocal_rank_fusion`'s own unweighted
    default -- a no-op) -- see that constant's own comment for the sweep
    (``k`` in ``{1, 2, 3, 5, 8, 10, 15, 20, 30}`` against the four measured
    regressions) and the root-cause finding: the four regressions trace to
    the FTS5 arm's OWN ranking (or a page's absence from both candidate
    lists entirely), not to how fusion weighs two otherwise-good rankings
    -- no fusion parameter can fix that from this side.

    Re-swept directly on the real embedder for issue athenaeum#1800: at the
    now-shipped ``guard_rank=1``, every ``k`` in the issue's grid
    (``{10, 20, 30, 60}``) produced the SAME real-model failure count -- a
    four-way tie, resolved by the winner rule's tie-break (larger ``k``
    preferred among ties) in favour of ``k=60``, which is also
    :data:`athenaeum.search._DEFAULT_RRF_K` (the RRF-standard value). Kept
    equal to it rather than moved. See ``docs/measurements/recall-hybrid-fusion-sweep.md`` for
    the full 96-combination table.

    Precedence: ``ATHENAEUM_RECALL_HYBRID_K`` env (a positive int) >
    ``recall.hybrid.k`` yaml (only read when ``recall.hybrid`` is the dict
    shape) > the search-module default. A malformed env value WARNs and
    falls through (see :func:`_env_number`); a non-int or non-positive
    yaml value is ignored the same way (``k=0`` divides by the raw rank
    alone, which is a valid RRF variant but not one this knob is meant to
    express -- pass a real positive int).
    """
    env_value = _env_number("ATHENAEUM_RECALL_HYBRID_K", int)
    if env_value is not None and env_value > 0:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("recall")
        if isinstance(cfg, dict):
            raw = cfg.get("hybrid")
            if isinstance(raw, dict):
                k_value = raw.get("k")
                if isinstance(k_value, int) and not isinstance(k_value, bool) and k_value > 0:
                    return k_value
    return RECALL_HYBRID_K_DEFAULT


def resolve_spend_ledger_path(config: dict[str, Any] | None) -> Path | None:
    """Resolve an explicit spend-ledger path override (env > yaml > None) (athenaeum#378).

    ``None`` means "use the default" — ``<cache_dir>/spend.jsonl`` under
    ``~/.cache/athenaeum`` (see :func:`athenaeum.spend.default_ledger_path`).
    Precedence: ``ATHENAEUM_SPEND_LEDGER`` env > ``spend.ledger_path`` yaml >
    ``None``. Chiefly a test/relocation seam. No seed in ``_DEFAULTS`` (athenaeum#231).
    """
    env = os.environ.get("ATHENAEUM_SPEND_LEDGER")
    if env is not None and env.strip():
        return Path(env).expanduser()
    if isinstance(config, dict):
        cfg = config.get("spend")
        if isinstance(cfg, dict):
            raw = cfg.get("ledger_path")
            if isinstance(raw, str) and raw.strip():
                return Path(raw).expanduser()
    return None


#: The shape a spend-ledger ``account`` label must have (athenaeum#3146): a
#: short opaque token. Anything else is dropped with a warning rather than
#: written, so a stray path or a pasted credential never lands in the ledger.
_SPEND_ACCOUNT_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def resolve_spend_account(config: dict[str, Any] | None) -> str | None:
    """Resolve the spend-ledger ``account`` label (env > yaml > None) (athenaeum#3146).

    An opaque operator-chosen name for whoever pays for this installation's
    model calls, such as ``team-api-key`` or ``personal``. Every spend
    record written while it is set carries it as ``account``, so a reader of
    ``spend.jsonl`` can attribute spend when one API key or subscription is
    shared by several tools. It is a label only: athenaeum never derives it
    from, or compares it with, the key or credential in use.

    Precedence: ``ATHENAEUM_SPEND_ACCOUNT`` env > ``spend.account`` yaml >
    ``None``. ``None`` means "not configured", and the ledger then leaves the
    ``account`` key out of the record entirely (it never writes ``null``).
    A blank value falls through to the next layer. A value that is not a
    short token (``[A-Za-z0-9._-]``, 1 to 64 characters) is dropped with a
    warning and resolves to ``None``; it never fails the run. One label per
    installation: a run split across providers writes the same label on
    every row.
    """
    raw: object = None
    source = ""
    env = os.environ.get("ATHENAEUM_SPEND_ACCOUNT")
    if env is not None and env.strip():
        raw, source = env.strip(), "ATHENAEUM_SPEND_ACCOUNT"
    elif isinstance(config, dict):
        cfg = config.get("spend")
        if isinstance(cfg, dict):
            value = cfg.get("account")
            if isinstance(value, str):
                if value.strip():
                    raw, source = value.strip(), "spend.account"
            elif value is not None:
                raw, source = value, "spend.account"
    if raw is None:
        return None
    if isinstance(raw, str) and _SPEND_ACCOUNT_RE.fullmatch(raw):
        return raw
    logger.warning(
        "ignoring invalid %s value: an account label must be 1-64 characters "
        "of letters, digits, '.', '_' or '-'; spend records will carry no "
        "account label",
        source,
    )
    return None


def resolve_spend_max_tokens_per_run(config: dict[str, Any] | None) -> int | None:
    """Resolve the per-run SUBSCRIPTION token ceiling (env > yaml > None) (athenaeum#378).

    A run served by the ``claude-cli`` provider consumes subscription quota
    rather than dollars, so its ceiling is a TOKEN count. When set and the
    run-level total tokens reach it, the pass stops early and loudly (the
    remaining intake defers to the next run, exactly like the ``max_api_calls``
    budget). Precedence: ``ATHENAEUM_SPEND_MAX_TOKENS_PER_RUN`` env >
    ``spend.max_tokens_per_run`` yaml > ``None`` (no ceiling).
    """
    return _resolve_optional_positive_number(
        config,
        "spend",
        "max_tokens_per_run",
        "ATHENAEUM_SPEND_MAX_TOKENS_PER_RUN",
        cast=int,
    )


def _system_local_timezone() -> tzinfo:
    """Best-effort resolve the host's local timezone as a stdlib ``tzinfo``.

    Tries ``/etc/localtime`` first — the standard Linux/macOS symlink into
    the system zoneinfo database (``/usr/share/zoneinfo/<Region>/<City>``)
    — which yields a NAMED :class:`~zoneinfo.ZoneInfo` that correctly
    observes DST transitions on either side of a day boundary. Falls back to
    ``datetime.now().astimezone().tzinfo`` — a fixed-offset ``timezone``
    object, correct for "right now" but blind to a future/past DST shift —
    when the symlink trick doesn't resolve (e.g. a container with no
    zoneinfo symlink, or a platform that lays out its tz data differently).
    Never raises: an unresolvable local zone falls all the way through to
    UTC, matching this module's "never crash a run over a config/environment
    quirk" contract for every other spend knob.

    ``$TZ`` precedence (athenaeum#2255 cause 4, recorded rather than changed --
    see that issue's "Out of scope" note; changing this is a product decision
    this fix does not have the authority to make): this function does NOT
    treat ``$TZ`` as a first-class input. The PRIMARY path above reads
    ``/etc/localtime`` via :func:`os.path.realpath` unconditionally, so
    ``TZ=America/New_York`` has no effect at all while ``/etc/localtime``
    resolves to a different zone (true on every stock Linux/macOS host).
    ``$TZ`` only gets a chance to matter in the FALLBACK branch below,
    because ``datetime.now().astimezone()`` asks the platform C library for
    the local offset, and that library's own ``localtime()`` call consults
    ``$TZ`` before ``/etc/localtime`` -- so the two reads can disagree on a
    host where ``$TZ`` is exported to something other than the system zone.
    """
    try:
        link = local.system_file_target("localtime")
        marker = "zoneinfo/"
        idx = link.find(marker)
        if idx != -1:
            return ZoneInfo(link[idx + len(marker) :])
    except (OSError, ZoneInfoNotFoundError, ValueError):
        pass
    return datetime.now().astimezone().tzinfo or timezone.utc


def resolve_spend_accounting_timezone(config: dict[str, Any] | None) -> tzinfo:
    """Resolve the timezone the per-day spend ceilings account against (athenaeum#1136).

    Every per-day ceiling (:func:`resolve_spend_max_tokens_per_day`,
    :func:`resolve_spend_max_usd_per_day`, and the weekly-percent derivation
    in :func:`resolve_spend_max_pct_per_day`) is enforced by
    :func:`athenaeum.spend.ceiling_tripped` against
    :func:`athenaeum.spend.spend_today`'s "since the start of the accounting
    day" window — this is the knob that decides where that day BEGINS.

    **Why this defaults to the system's local timezone, not UTC** (issue
    athenaeum#1136): a per-day ceiling is an OPERATOR budget — "how much may be
    spent today" means the operator's today. A UTC-midnight default silently
    opens the accounting window mid-evening for any operator west of UTC:
    for an operator in US Eastern time (UTC-4/-5), UTC midnight lands at
    20:00/19:00 local — squarely inside a typical evening working session —
    so that session can exhaust the WHOLE day's ceiling before a scheduled
    job firing after local midnight (but still inside the SAME UTC calendar
    day) ever gets a fresh window. That was observed in production: a
    nightly librarian run at 02:16 local inherited a ceiling an evening
    session had already exhausted three hours earlier, and compiled zero
    entities on every observed night. Defaulting to UTC would leave this
    starvation in place until an operator discovers the config key and sets
    it themselves — exactly what makes it a bug rather than a setting. An
    operator who already runs in UTC sees zero behavior change (their local
    day already equals the UTC day).

    Precedence: ``ATHENAEUM_SPEND_ACCOUNTING_TIMEZONE`` env >
    ``spend.accounting_timezone`` yaml > the system's local timezone (see
    :func:`_system_local_timezone`). Both the env var and the yaml key take
    an IANA zone name (e.g. ``America/New_York``). A name
    :class:`~zoneinfo.ZoneInfo` cannot resolve — a typo, or a name absent
    from the running system's tzdata — WARNs and falls back to UTC rather
    than raising: a malformed timezone string must never crash a run any
    more than a malformed number does elsewhere in this module (see
    :func:`_env_number`).
    """
    env = os.environ.get("ATHENAEUM_SPEND_ACCOUNTING_TIMEZONE")
    name: str | None = None
    source = "env"
    if env is not None and env.strip():
        name = env.strip()
    elif isinstance(config, dict):
        cfg = config.get("spend")
        if isinstance(cfg, dict):
            raw = cfg.get("accounting_timezone")
            if isinstance(raw, str) and raw.strip():
                name = raw.strip()
                source = "yaml"
    if name is None:
        return _system_local_timezone()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        logger.warning(
            "spend.accounting_timezone=%r (from %s) is not a valid IANA "
            "timezone name (%s) -- falling back to UTC for per-day spend "
            "accounting (issue athenaeum#1136)",
            name,
            source,
            exc,
        )
        return timezone.utc


def resolve_spend_max_tokens_per_day(config: dict[str, Any] | None) -> int | None:
    """Resolve the per-day SUBSCRIPTION token ceiling (env > yaml > None) (athenaeum#378).

    Summed across every ledger record on the subscription path since the
    start of the current ACCOUNTING day (issue athenaeum#1136 — see
    :func:`resolve_spend_accounting_timezone`; UTC by default only when the
    operator's own local timezone is UTC), plus the current run's accrued
    tokens. Precedence: ``ATHENAEUM_SPEND_MAX_TOKENS_PER_DAY`` env >
    ``spend.max_tokens_per_day`` yaml > ``None`` (no ceiling). Needs the spend
    ledger: set with ``spend.ledger_enabled: false``, the configuration is refused
    at load (athenaeum#3373).
    """
    return _resolve_optional_positive_number(
        config,
        "spend",
        "max_tokens_per_day",
        "ATHENAEUM_SPEND_MAX_TOKENS_PER_DAY",
        cast=int,
    )


#: Shipped per-run API dollar limit, applied when ``spend.max_usd_per_run`` is
#: absent (issue athenaeum#3372). Enough for an ordinary nightly run on a
#: personal corpus, low enough that a mistake is cheap.
DEFAULT_SPEND_MAX_USD_PER_RUN = 10.0
#: Shipped per-day API dollar limit, applied when ``spend.max_usd_per_day`` is
#: absent AND the spend ledger is on (a per-day limit is computed from it).
DEFAULT_SPEND_MAX_USD_PER_DAY = 20.0

#: Where a resolved dollar limit came from, for ``doctor`` / ``status`` output.
SPEND_SOURCE_ENV = "environment"
SPEND_SOURCE_RUN = "run override"  # passed to the run by its caller (athenaeum#3379)
SPEND_SOURCE_CONFIG = "config"
SPEND_SOURCE_DEFAULT = "default"
SPEND_SOURCE_NONE = "none"  # explicitly disabled, or an unusable explicit value
SPEND_SOURCE_SKIPPED = "skipped"  # per-day default skipped: spend ledger off

_SPEND_NO_LIMIT_WORDS = ("none", "null")

#: The ``spend`` config keys the dollar and token resolvers read. Named once so
#: messages that tell the operator which key to raise (the deferred-work
#: manifest header, ``doctor``) use one spelling (issue athenaeum#3407). The
#: resolvers keep the key as a literal (a generic parity test reads it from
#: their source), so ``tests/test_3407_spend_limit_reporting.py`` pins each
#: constant to the key its resolver actually reads.
SPEND_KEY_MAX_USD_PER_RUN = "max_usd_per_run"
SPEND_KEY_MAX_USD_PER_DAY = "max_usd_per_day"
SPEND_KEY_MAX_TOKENS_PER_RUN = "max_tokens_per_run"
SPEND_KEY_MAX_TOKENS_PER_DAY = "max_tokens_per_day"


class SpendLimit(NamedTuple):
    """One resolved API dollar limit: its value (``None`` = no limit) and origin."""

    value: float | None
    source: str

    @property
    def is_default(self) -> bool:
        return self.source == SPEND_SOURCE_DEFAULT


def _resolve_spend_usd_limit(
    config: dict[str, Any] | None,
    key: str,
    env_var: str,
    default: float,
    *,
    needs_ledger: bool,
) -> SpendLimit:
    """Resolve a dollar limit with a shipped default (issue athenaeum#3372).

    Precedence: env > yaml > shipped default. The environment word ``none`` or
    ``null`` (case-insensitive, padding ignored) means "no limit" and beats
    yaml. An env number above
    zero wins; an env value of zero or below, or a malformed one, is read as
    unset (its meaning before the default existed). In yaml, an ABSENT key
    takes the default, while an explicit ``null`` means no limit; an explicit
    zero, negative, boolean or non-numeric value also keeps its pre-default
    meaning (no limit). This is the one place that tells "absent" from
    "explicit null": ``load_config`` keeps a ``null`` as ``None`` under the key.
    ``needs_ledger`` marks the per-day limit, whose default is skipped when the
    spend ledger is off (the per-day total cannot be computed without it); an
    explicitly configured per-day value still applies.
    """
    if env_var == "ATHENAEUM_SPEND_MAX_USD_PER_RUN":
        # Issue athenaeum#3379: a caller's explicit per-run limit (the drain's
        # per-window budget) beats the environment and yaml alike.
        from athenaeum import run_overrides

        held = run_overrides.active()
        if held is not None and held.spend_max_usd_per_run is not None:
            return SpendLimit(held.spend_max_usd_per_run, SPEND_SOURCE_RUN)
    raw_env = os.environ.get(env_var)
    if raw_env is not None and raw_env.strip().lower() in _SPEND_NO_LIMIT_WORDS:
        return SpendLimit(None, SPEND_SOURCE_NONE)
    value = _env_number(env_var, float)
    # ``inf`` / ``1e999`` parse as floats but are not limits: reading them as
    # "no limit" would add undocumented spellings, so they fall through like
    # any malformed value (``nan`` already does, since it is not above zero).
    if value is not None and math.isfinite(value) and value > 0:
        return SpendLimit(value, SPEND_SOURCE_ENV)

    cfg = config.get("spend") if isinstance(config, dict) else None
    if isinstance(cfg, dict) and key in cfg:
        raw = cfg[key]
        if raw is None or isinstance(raw, bool):
            return SpendLimit(None, SPEND_SOURCE_NONE)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return SpendLimit(None, SPEND_SOURCE_NONE)
        if math.isfinite(value):
            if value > 0:
                return SpendLimit(value, SPEND_SOURCE_CONFIG)
            return SpendLimit(None, SPEND_SOURCE_NONE)
        # A non-finite value (``.inf``, ``.nan``) is malformed, not "no limit":
        # fall through to the default. Only ``null`` / ``none`` disable.

    if needs_ledger and not resolve_spend_ledger_enabled(config):
        return SpendLimit(None, SPEND_SOURCE_SKIPPED)
    return SpendLimit(default, SPEND_SOURCE_DEFAULT)


def spend_usd_per_run_limit(config: dict[str, Any] | None) -> SpendLimit:
    """The per-run dollar limit in force and where it came from (athenaeum#3372)."""
    return _resolve_spend_usd_limit(
        config,
        "max_usd_per_run",
        "ATHENAEUM_SPEND_MAX_USD_PER_RUN",
        DEFAULT_SPEND_MAX_USD_PER_RUN,
        needs_ledger=False,
    )


def spend_usd_per_day_limit(config: dict[str, Any] | None) -> SpendLimit:
    """The per-day dollar limit in force and where it came from (athenaeum#3372)."""
    return _resolve_spend_usd_limit(
        config,
        "max_usd_per_day",
        "ATHENAEUM_SPEND_MAX_USD_PER_DAY",
        DEFAULT_SPEND_MAX_USD_PER_DAY,
        needs_ledger=True,
    )


def invalid_spend_usd_limit_values(
    config: dict[str, Any] | None,
) -> list[tuple[str, Any]]:
    """Dollar-limit keys present in yaml with a value that is not a usable limit.

    A usable value is a positive finite number, ``null``, or one of the
    documented no-limit words (``none`` / ``null``, case-insensitive). Anything
    else (a typo such as ``1O``, zero, a negative number, a boolean, ``.inf``)
    does not set the limit the operator meant, so ``doctor`` warns on it
    (issue athenaeum#3407). Returns ``(key, raw value)`` pairs, per-run first.
    """
    cfg = config.get("spend") if isinstance(config, dict) else None
    if not isinstance(cfg, dict):
        return []
    bad: list[tuple[str, Any]] = []
    for key in (SPEND_KEY_MAX_USD_PER_RUN, SPEND_KEY_MAX_USD_PER_DAY):
        if key not in cfg:
            continue
        raw = cfg[key]
        if raw is None:
            continue
        if isinstance(raw, str) and raw.strip().lower() in _SPEND_NO_LIMIT_WORDS:
            continue
        if not isinstance(raw, bool):
            try:
                if math.isfinite(float(raw)) and float(raw) > 0:
                    continue
            except (TypeError, ValueError):
                pass
        bad.append((key, raw))
    return bad


def spend_limit_fields(limit: SpendLimit) -> dict[str, Any]:
    """Machine-readable form of one dollar limit (issue athenaeum#3407).

    ``amount`` is dollars, or ``None`` for no limit; ``source`` is one of
    ``environment``, ``config``, ``default``, ``none`` (explicitly disabled or
    unusable value) or ``skipped`` (per-day default skipped, ledger off);
    ``is_default`` is True when the shipped default applies.
    """
    return {
        "amount": limit.value,
        "source": limit.source,
        "is_default": limit.is_default,
    }


_SPEND_SHIPPED_DEFAULTS = {
    "per-run": DEFAULT_SPEND_MAX_USD_PER_RUN,
    "per run": DEFAULT_SPEND_MAX_USD_PER_RUN,
    "per-day": DEFAULT_SPEND_MAX_USD_PER_DAY,
    "per day": DEFAULT_SPEND_MAX_USD_PER_DAY,
}


#: Qualifier ``doctor`` / ``status`` add when the GLOBAL provider is not
#: metered per call. The limit is still in force for a per-step provider
#: override to the metered API and for ``athenaeum drain``, so the value is
#: always printed (athenaeum#3372); this only says where it bites.
SPEND_NON_METERED_QUALIFIER = (
    "applies to metered API calls, which this configuration makes only for "
    "per-step overrides and drain"
)


def format_spend_limit(
    label: str, limit: SpendLimit, *, metered: bool = True
) -> str:
    """One human line for a dollar limit in force, shared by ``doctor`` and ``status``.

    Says whether the value is the shipped default, so the operator can tell a
    limit they chose from one they inherited (issue athenaeum#3372).
    """
    if limit.source == SPEND_SOURCE_SKIPPED:
        return f"{label}: no limit (default skipped: the spend ledger is off)"
    if limit.value is None:
        return f"{label}: no limit (set explicitly)"
    origin = {
        SPEND_SOURCE_DEFAULT: "default",
        SPEND_SOURCE_ENV: "set in the environment",
        SPEND_SOURCE_RUN: "set by the caller of this run",
        SPEND_SOURCE_CONFIG: "set in athenaeum.yaml",
    }[limit.source]
    shipped = _SPEND_SHIPPED_DEFAULTS.get(label)
    if limit.source != SPEND_SOURCE_DEFAULT and limit.value == shipped:
        # The ``init`` template writes the shipped values, so a fresh config
        # holds exactly the default: say so rather than hiding it as "custom".
        origin = f"default value, {origin}"
    if not metered:
        origin = f"{origin}; {SPEND_NON_METERED_QUALIFIER}"
    return f"{label}: ${limit.value:.2f} ({origin})"


def resolve_spend_max_usd_per_run(config: dict[str, Any] | None) -> float | None:
    """Resolve the per-run API DOLLAR ceiling (env > yaml > 10.0) (athenaeum#378, athenaeum#3372).

    A run served by the metered ``anthropic`` API path is constrained in real
    dollars. When set and the run's estimated USD reaches it, the pass stops
    early and loudly. Absent keys take the shipped default of 10 US dollars;
    ``null`` in yaml or the word ``none`` in the environment variable means no
    limit. Precedence: ``ATHENAEUM_SPEND_MAX_USD_PER_RUN`` env >
    ``spend.max_usd_per_run`` yaml > ``10.0``.
    """
    return _resolve_spend_usd_limit(
        config,
        "max_usd_per_run",
        "ATHENAEUM_SPEND_MAX_USD_PER_RUN",
        DEFAULT_SPEND_MAX_USD_PER_RUN,
        needs_ledger=False,
    ).value


def resolve_spend_max_usd_per_day(config: dict[str, Any] | None) -> float | None:
    """Resolve the per-day API DOLLAR ceiling (env > yaml > 20.0) (athenaeum#378, athenaeum#3372).

    Summed across every ledger record on the metered API path since the
    start of the current ACCOUNTING day (issue athenaeum#1136 — see
    :func:`resolve_spend_accounting_timezone`; UTC by default only when the
    operator's own local timezone is UTC), plus the current run's accrued
    USD. An absent key takes the shipped default of 20 US dollars, but only
    while the spend ledger is on; ``null`` in yaml or the word ``none`` in the
    environment variable means no limit. Precedence:
    ``ATHENAEUM_SPEND_MAX_USD_PER_DAY`` env > ``spend.max_usd_per_day`` yaml >
    ``20.0`` (ledger on) or ``None`` (ledger off). Needs the spend ledger: set
    explicitly with ``spend.ledger_enabled: false``, the configuration is refused
    at load (athenaeum#3373); only the default is skipped.
    """
    return _resolve_spend_usd_limit(
        config,
        "max_usd_per_day",
        "ATHENAEUM_SPEND_MAX_USD_PER_DAY",
        DEFAULT_SPEND_MAX_USD_PER_DAY,
        needs_ledger=True,
    ).value


def resolve_spend_weekly_token_limit(config: dict[str, Any] | None) -> int | None:
    """Resolve the operator-declared SUBSCRIPTION weekly token limit (athenaeum#785).

    Claude Code subscription limits are rolling-window and are not exposed to
    athenaeum as a readable quota, so there is no denominator to derive a
    percentage ceiling from until the operator states one. This value is that
    denominator — combined with :func:`resolve_spend_max_pct_per_day` it
    produces an effective daily subscription token ceiling of
    ``weekly_token_limit / 7 * (max_pct_per_day / 100)`` (see
    :func:`athenaeum.spend.ceiling_tripped`). On its own (the other knob
    unset) it does nothing — strictly opt-in, like the subscription token
    ceilings. (The API dollar limits are the exception: they ship defaults.)
    Precedence: ``ATHENAEUM_SPEND_WEEKLY_TOKEN_LIMIT`` env >
    ``spend.weekly_token_limit`` yaml > ``None`` (no ceiling).
    """
    return _resolve_optional_positive_number(
        config,
        "spend",
        "weekly_token_limit",
        "ATHENAEUM_SPEND_WEEKLY_TOKEN_LIMIT",
        cast=int,
    )


def resolve_spend_max_pct_per_day(config: dict[str, Any] | None) -> float | None:
    """Resolve the max-percent-of-weekly-allowance-per-day knob (athenaeum#785).

    Paired with :func:`resolve_spend_weekly_token_limit`: this is the percentage
    taken OF that weekly figure to produce a daily subscription token ceiling.
    On its own (the weekly limit unset) it does nothing — there is no
    denominator to apply a percentage to, so setting only one of the two knobs
    leaves behavior unchanged, exactly like every other ceiling's opt-in
    contract. Precedence: ``ATHENAEUM_SPEND_MAX_PCT_PER_DAY`` env >
    ``spend.max_pct_per_day`` yaml > ``None`` (no ceiling). Needs the spend
    ledger: paired with a weekly limit and ``spend.ledger_enabled: false``, the
    configuration is refused at load (athenaeum#3373).
    """
    return _resolve_optional_positive_number(
        config,
        "spend",
        "max_pct_per_day",
        "ATHENAEUM_SPEND_MAX_PCT_PER_DAY",
        cast=float,
    )


def spend_per_day_limits_without_ledger(config: dict[str, Any] | None) -> list[str]:
    """Per-day limits the operator SET while the spend ledger is off (athenaeum#3373).

    A per-day limit adds earlier spend from the spend ledger. With the ledger
    off there is none, so the limit would count only the current run and read
    stronger than it is. Returns one label per such limit, empty when the ledger
    is on or no per-day limit was set.

    "Set" means chosen by the operator, in ``athenaeum.yaml`` or in the
    environment (both beat the default, as in every resolver): a usable
    ``max_usd_per_day`` or ``max_tokens_per_day``, or a ``max_pct_per_day``
    together with a ``weekly_token_limit`` (the pair that makes the percentage a
    ceiling; one alone limits nothing). A limit that is only the shipped default
    is not listed: it is skipped with a notice instead (athenaeum#3372). An
    explicit ``null`` / ``none`` or an unusable value sets no limit and is not
    listed. The ledger's own state is read through
    :func:`resolve_spend_ledger_enabled`, so the environment counts there too.
    """
    if resolve_spend_ledger_enabled(config):
        return []
    found: list[str] = []
    day_usd = spend_usd_per_day_limit(config)
    if day_usd.value is not None and day_usd.source in (SPEND_SOURCE_ENV, SPEND_SOURCE_CONFIG):
        found.append(f"spend.{SPEND_KEY_MAX_USD_PER_DAY}")
    if resolve_spend_max_tokens_per_day(config) is not None:
        found.append(f"spend.{SPEND_KEY_MAX_TOKENS_PER_DAY}")
    if (
        resolve_spend_max_pct_per_day(config) is not None
        and resolve_spend_weekly_token_limit(config) is not None
    ):
        found.append("spend.max_pct_per_day")
    return found


def spend_per_day_ledger_message(limits: list[str]) -> str:
    """The configuration error for *limits* from :func:`spend_per_day_limits_without_ledger`."""
    return (
        f"{', '.join(limits)} set while spend.ledger_enabled is false: a per-day limit "
        "adds up earlier spend from the spend ledger, so with the ledger off it would "
        "count only the current run. Turn the ledger back on (spend.ledger_enabled: true, "
        "or unset ATHENAEUM_SPEND_LEDGER_ENABLED), or remove the per-day limit"
    )


def check_spend_per_day_needs_ledger(config: dict[str, Any] | None) -> None:
    """Refuse a per-day spending limit set while the spend ledger is off (athenaeum#3373).

    Raises :class:`StorageConfigError` naming the limit key(s) and
    ``spend.ledger_enabled``, so a limit that reads as a daily cap but counts only
    one run stops at configuration load. A per-day default is not refused: it is
    skipped (:func:`spend_usd_per_day_limit`). See
    :func:`spend_per_day_limits_without_ledger` for what counts as set.
    """
    limits = spend_per_day_limits_without_ledger(config)
    if limits:
        raise StorageConfigError(spend_per_day_ledger_message(limits))


#: Default headroom-warning threshold (issue athenaeum#926): a run that ends at
#: or above this percentage of EITHER API dollar ceiling
#: (:func:`resolve_spend_max_usd_per_run` / :func:`resolve_spend_max_usd_per_day`)
#: gets a warning before the ceiling itself trips. See
#: :func:`resolve_spend_warning_threshold_pct`.
DEFAULT_SPEND_WARNING_THRESHOLD_PCT = 75.0


def resolve_spend_warning_threshold_pct(config: dict[str, Any] | None) -> float:
    """Resolve the spend-headroom warning threshold, as a percent of either
    API dollar cap (issue athenaeum#926).

    Unlike the ceilings above, this knob is NOT opt-in — it always resolves to
    a usable value (:data:`DEFAULT_SPEND_WARNING_THRESHOLD_PCT` when unset),
    because the warning it gates is meant to fire by default the first time a
    run gets close to a dollar limit in force (the shipped defaults count);
    there is nothing to warn about only when both ``max_usd_per_run`` and
    ``max_usd_per_day`` are switched off (see :func:`athenaeum.spend.spend_headroom`,
    which reports a distinct "not configured" state for that case rather than
    reading as 0% or 100% consumed). Precedence:
    ``ATHENAEUM_SPEND_WARNING_THRESHOLD_PCT`` env > ``spend.warning_threshold_pct``
    yaml > ``75.0``. A ``bool`` / non-numeric / ``<= 0`` value (env or yaml)
    falls through to the default — a zero/negative threshold would warn on
    every run, including one that spent nothing. No seed in ``_DEFAULTS``
    (issue athenaeum#231), matching every other spend knob in this module.
    """
    value = _env_number("ATHENAEUM_SPEND_WARNING_THRESHOLD_PCT", float)
    if value is not None and value > 0:
        return value
    if isinstance(config, dict):
        cfg = config.get("spend")
        if isinstance(cfg, dict):
            raw = cfg.get("warning_threshold_pct")
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = float(raw)
                except (TypeError, ValueError):
                    value = None
                if value is not None and value > 0:
                    return value
    return DEFAULT_SPEND_WARNING_THRESHOLD_PCT


# ---------------------------------------------------------------------------
# Stale-page review queue + bounded nightly re-audit (issue athenaeum#1630)
# ---------------------------------------------------------------------------

#: Default staleness age, in days, for :func:`resolve_audit_stale_after_days`.
DEFAULT_AUDIT_STALE_AFTER_DAYS = 90

#: Default share of :func:`resolve_spend_max_usd_per_day` the nightly drain
#: (issue athenaeum#1630) may spend, for :func:`resolve_audit_nightly_spend_share`.
DEFAULT_AUDIT_NIGHTLY_SPEND_SHARE = 0.5


def resolve_audit_stale_after_days(config: dict[str, Any] | None) -> int:
    """Resolve the stale-page age threshold, in days (issue athenaeum#1630).

    A page whose ``last_audited`` is missing, or older than this many days,
    is stale (see :mod:`athenaeum.audit_queue`). NOT opt-in — always
    resolves to a usable value (:data:`DEFAULT_AUDIT_STALE_AFTER_DAYS` when
    unset), mirroring :func:`resolve_spend_warning_threshold_pct`'s "always
    resolves" shape rather than the ceilings' "unset means off" shape,
    because the stale-page REPORT itself is always on (only the nightly
    drain phase is opt-in — see :func:`resolve_audit_nightly_max_pages`).
    Precedence: ``ATHENAEUM_AUDIT_STALE_AFTER_DAYS`` env > ``audit.stale_after_days``
    yaml > ``90``. A ``bool`` / non-int / ``<= 0`` value (env or yaml) falls
    through to the default — a zero/negative age would mark every page
    stale unconditionally.
    """
    value = _env_number("ATHENAEUM_AUDIT_STALE_AFTER_DAYS", int)
    if value is not None and value > 0:
        return value
    if isinstance(config, dict):
        cfg = config.get("audit")
        if isinstance(cfg, dict):
            raw = cfg.get("stale_after_days")
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = int(raw)
                except (TypeError, ValueError):
                    value = None
                if value is not None and value > 0:
                    return value
    return DEFAULT_AUDIT_STALE_AFTER_DAYS


#: Default date-fill mode for :func:`resolve_audit_date_fill` (issue athenaeum#1667
#: Decision 1, option A): only a stated role/event/effective date may fill
#: ``valid_from``/``valid_until``; contact/ingestion metadata is excluded
#: in code (see :func:`athenaeum.audit._excluded_date_values`). ``off`` is
#: the documented fallback (option B): date filling is disabled entirely.
DEFAULT_AUDIT_DATE_FILL = "constrained"


def resolve_audit_date_fill(config: dict[str, Any] | None) -> str:
    """Resolve the audit date-fill mode (issue athenaeum#1667 Decision 1).

    Precedence: ``ATHENAEUM_AUDIT_DATE_FILL`` env > ``audit.date_fill`` yaml
    > ``"constrained"``. Only ``"constrained"`` and ``"off"`` are valid
    values (case-insensitive); anything else -- malformed env override,
    unrecognised yaml value, missing config -- falls back to
    :data:`DEFAULT_AUDIT_DATE_FILL`, the safer default that still routes
    every fill through :func:`athenaeum.audit._excluded_date_values`
    rather than silently accepting every model-proposed date.
    """
    env = os.environ.get("ATHENAEUM_AUDIT_DATE_FILL")
    if isinstance(env, str) and env.strip().lower() in ("constrained", "off"):
        return env.strip().lower()
    if isinstance(config, dict):
        cfg = config.get("audit")
        if isinstance(cfg, dict):
            raw = cfg.get("date_fill")
            if isinstance(raw, str) and raw.strip().lower() in ("constrained", "off"):
                return raw.strip().lower()
    return DEFAULT_AUDIT_DATE_FILL


#: Default decay horizon, in days, for a page the audit pass classifies
#: into one of the operator-named transitory classes (issue athenaeum#1713 —
#: decision recorded on athenaeum#1626, 2026-09-16: an incident record, a
#: deployment-status page, an operational source note, or a reference page
#: mirroring a GitHub issue) whose own body states no end date. Used as the
#: horizon added to the page's ``last_audited`` date to produce
#: ``valid_until`` — see :func:`athenaeum.audit._apply_transitory_class`.
#: OPERATOR-ADJUSTABLE (env or yaml, see :func:`resolve_audit_transitory_horizon_days`)
#: — 90 days is this issue's own recommendation: long enough that a
#: normal-cadence status/source page is still current when read, short
#: enough that it visibly decays within a quarter.
DEFAULT_AUDIT_TRANSITORY_HORIZON_DAYS = 90


def resolve_audit_transitory_horizon_days(config: dict[str, Any] | None) -> int:
    """Resolve the transitory-class default decay horizon, in days (issue athenaeum#1713).

    Precedence: ``ATHENAEUM_AUDIT_TRANSITORY_HORIZON_DAYS`` env >
    ``audit.transitory_horizon_days`` yaml > :data:`DEFAULT_AUDIT_TRANSITORY_HORIZON_DAYS`
    — mirrors :func:`resolve_audit_date_fill`'s precedence shape, placed
    alongside it per this issue's own plan. A non-positive, non-numeric, or
    ``bool`` override (env or yaml) falls back to the default rather than
    producing a zero-or-negative (or immediately-expired) window.
    """
    env_value = _env_number("ATHENAEUM_AUDIT_TRANSITORY_HORIZON_DAYS", int)
    if env_value is not None and env_value > 0:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("audit")
        if isinstance(cfg, dict):
            raw = cfg.get("transitory_horizon_days")
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = int(raw)
                except (TypeError, ValueError):
                    value = None
                if value is not None and value > 0:
                    return value
    return DEFAULT_AUDIT_TRANSITORY_HORIZON_DAYS


#: Default decay horizon, in days, for a ``bucket: daily`` page whose own
#: frontmatter declares no ``valid_until`` (issue athenaeum#1840). One day is
#: the literal meaning of the bucket name — a daily-churn page written today
#: is still current tomorrow and no longer current the day after.
#: OPERATOR-ADJUSTABLE (env or yaml, see :func:`resolve_decay_horizon_days`).
DEFAULT_DECAY_DAILY_HORIZON_DAYS = 1

#: Default decay horizon, in days, for a ``bucket: weekly`` page whose own
#: frontmatter declares no ``valid_until`` (issue athenaeum#1840). Seven days,
#: for the same reason the daily default is one.
#: OPERATOR-ADJUSTABLE (env or yaml, see :func:`resolve_decay_horizon_days`).
DEFAULT_DECAY_WEEKLY_HORIZON_DAYS = 7


def resolve_decay_horizon_days(bucket: str, config: dict[str, Any] | None = None) -> int:
    """Resolve the decay horizon, in days, for a memory *bucket* (issue athenaeum#1840).

    Precedence per bucket, mirroring
    :func:`resolve_audit_transitory_horizon_days` exactly — env > yaml >
    code default:

    - ``daily``  => ``ATHENAEUM_DECAY_DAILY_HORIZON_DAYS`` env >
      ``decay.daily_horizon_days`` yaml > :data:`DEFAULT_DECAY_DAILY_HORIZON_DAYS`
    - ``weekly`` => ``ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS`` env >
      ``decay.weekly_horizon_days`` yaml > :data:`DEFAULT_DECAY_WEEKLY_HORIZON_DAYS`

    Every OTHER value — ``durable``, the unset ``""``, or anything outside
    :data:`athenaeum.models.MEMORY_BUCKETS` — resolves to ``0``, which callers
    read as "this bucket has NO horizon; derive no ``valid_until`` at all".
    ``durable`` is the load-bearing case: a durable page must never acquire a
    derived expiry, so there is deliberately no ``decay.durable_horizon_days``
    knob for an operator to set one with.

    A non-positive, non-numeric, or ``bool`` override (env or yaml) falls back
    to the default rather than producing a zero-or-negative (i.e.
    immediately-expired) window — same posture as
    :func:`resolve_audit_transitory_horizon_days`, and the reason this
    resolver can never turn a live page into an already-expired one by
    accident.

    ``bucket``-first signature: the bucket is the knob SELECTOR (which of the
    two horizon families to resolve), not a value read out of *config*.
    """
    if bucket == "daily":
        return _resolve_decay_horizon_knob(
            config, "daily_horizon_days", "ATHENAEUM_DECAY_DAILY_HORIZON_DAYS",
            DEFAULT_DECAY_DAILY_HORIZON_DAYS,
        )
    if bucket == "weekly":
        return _resolve_decay_horizon_knob(
            config, "weekly_horizon_days", "ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS",
            DEFAULT_DECAY_WEEKLY_HORIZON_DAYS,
        )
    return 0


def _resolve_decay_horizon_knob(
    config: dict[str, Any] | None, yaml_key: str, env_var: str, default: int
) -> int:
    """One bucket's ``decay.<yaml_key>`` knob: env > yaml > *default*.

    Factored out so :func:`resolve_decay_horizon_days`' two branches cannot
    drift apart in precedence or in malformed-value posture.
    """
    env_value = _env_number(env_var, int)
    if env_value is not None and env_value > 0:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("decay")
        if isinstance(cfg, dict):
            raw = cfg.get(yaml_key)
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = int(raw)
                except (TypeError, ValueError):
                    value = None
                if value is not None and value > 0:
                    return value
    return default


def resolve_audit_nightly_max_pages(config: dict[str, Any] | None) -> int | None:
    """Resolve the nightly re-audit drain's per-run page cap (issue athenaeum#1630).

    Strictly opt-in, like the subscription token ceilings this module resolves
    (:func:`_resolve_optional_positive_number`; the API dollar limits are the
    exception, they ship defaults): unset means ``None``, and
    :func:`athenaeum.audit_queue.run_nightly_drain` treats ``None`` as "the
    phase does not run at all" — the librarian's nightly re-audit phase
    (``athenaeum.librarian._run_audit_nightly_drain_phase``) is OFF by
    default and only wires in once an operator sets this key. Precedence:
    ``ATHENAEUM_AUDIT_NIGHTLY_MAX_PAGES`` env > ``audit.nightly_max_pages``
    yaml > ``None`` (disabled).
    """
    return _resolve_optional_positive_number(
        config,
        "audit",
        "nightly_max_pages",
        "ATHENAEUM_AUDIT_NIGHTLY_MAX_PAGES",
        cast=int,
    )


def resolve_audit_nightly_spend_share(config: dict[str, Any] | None) -> float:
    """Resolve the nightly drain's share of the daily spend ceiling (athenaeum#1630).

    The fraction of :func:`resolve_spend_max_usd_per_day` the nightly
    re-audit drain (issue athenaeum#1630) may spend before it stops
    submitting further pages this run and records the remainder of its
    page window as skipped for budget — see
    :func:`athenaeum.audit_queue.run_nightly_drain`. This knob NEVER changes
    the underlying daily USD ceiling itself, via yaml or otherwise (out of
    scope for athenaeum#1630); it only narrows how much of that
    ceiling the nightly drain, specifically, may claim on top of whatever
    else has already spent today. The daily ceiling now ships a default
    (20 US dollars while the spend ledger is on), so this share applies on a
    default install too. Only when the daily limit is switched off (``null`` /
    ``none``, or the ledger is off so the default is skipped) does this knob
    do nothing — the drain is then bounded only by
    :func:`resolve_audit_nightly_max_pages`. NOT opt-in itself — always
    resolves to a usable fraction (:data:`DEFAULT_AUDIT_NIGHTLY_SPEND_SHARE`
    when unset). Precedence: ``ATHENAEUM_AUDIT_NIGHTLY_SPEND_SHARE`` env >
    ``audit.nightly_spend_share`` yaml > ``0.5``. A ``bool`` / non-numeric /
    value outside ``(0, 1]`` (env or yaml) falls through to the default.
    """
    value = _env_number("ATHENAEUM_AUDIT_NIGHTLY_SPEND_SHARE", float)
    if value is not None and 0.0 < value <= 1.0:
        return value
    if isinstance(config, dict):
        cfg = config.get("audit")
        if isinstance(cfg, dict):
            raw = cfg.get("nightly_spend_share")
            if raw is not None and not isinstance(raw, bool):
                try:
                    value = float(raw)
                except (TypeError, ValueError):
                    value = None
                if value is not None and 0.0 < value <= 1.0:
                    return value
    return DEFAULT_AUDIT_NIGHTLY_SPEND_SHARE


#: Code default for the classify-model knob (env ``ATHENAEUM_CLASSIFY_MODEL`` >
#: yaml ``models.classify`` > this literal, via :func:`resolve_model`).
#: Single-sourced HERE (issue athenaeum#640) rather than in :mod:`athenaeum.tiers`:
#: ``contradictions``, ``reasoning_tiers``, ``query_topics`` and ``claim_kind``
#: all read it, and importing it top-level from the L4 ``tiers`` hub was the
#: ``contradictions`` -> ``tiers`` back-edge that pinned the
#: ``{answers, contradictions, resolutions, tiers}`` residual import SCC (athenaeum#545
#: audit M8). ``config`` is a low leaf every reader can depend on acyclically.
DEFAULT_CLASSIFY_MODEL = "claude-haiku-4-5-20251001"

#: Code default for the ``reasoning_t2`` model knob (athenaeum#2647). Lives here, not
#: in ``reasoning_tiers``, so :mod:`athenaeum.relevance_classify` (reached from
#: ``batch``) can resolve the reasoning tier's model without importing the
#: module whose import graph would close a cycle through ``batch``.
#: ``reasoning_tiers.DEFAULT_T2_MODEL`` is this same value.
DEFAULT_REASONING_T2_MODEL = "claude-opus-4-8"  # Opus 4.8 (was 4.1, retiring; athenaeum#633)

#: Code default for the verify-model knob (issue athenaeum#1717's proposer/
#: verifier split): a stronger model re-checks a sample of the cheap
#: classify-knob model's proposals. Same env>yaml>literal resolution via
#: :func:`resolve_model`, knob name ``"verify"``.
DEFAULT_VERIFY_MODEL = "claude-sonnet-5"


def resolve_model(
    knob: str,
    env_var: str,
    default: str,
    config: dict[str, Any] | None = None,
) -> str:
    """Resolve a model id from env > yaml ``models.<knob>`` > code default.

    Issue athenaeum#232. Mirrors :func:`athenaeum.librarian.librarian_max_api_calls`:
    the env var wins over the yaml key so an operator can swap a model for a
    single run without editing config, and the yaml key is read only when
    the operator actually set it — no seed in ``_DEFAULTS`` (issue athenaeum#231).
    Non-string or blank yaml values fall through to *default*. The
    contradiction-resolver model routes through here too, via
    :func:`athenaeum.resolutions._get_model` (knob ``resolve``), passing
    :data:`athenaeum.resolutions.DEFAULT_RESOLVE_MODEL` straight through as
    *default* -- the legacy ``resolve.model`` yaml key it used to thread in
    below ``models.resolve`` was removed in athenaeum#2463.
    """
    env = os.environ.get(env_var)
    if env:
        return env
    if isinstance(config, dict):
        models = config.get("models")
        if isinstance(models, dict):
            raw = models.get(knob)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return default


def get_classify_model(config: dict[str, Any] | None = None) -> str:
    """The ``classify`` knob's model: env ``ATHENAEUM_CLASSIFY_MODEL`` > yaml
    ``models.classify`` > :data:`DEFAULT_CLASSIFY_MODEL` (issue athenaeum#232).

    The one definition behind ``tiers``, ``claim_kind`` and ``decay_bucket``'s
    ``_get_classify_model`` (athenaeum#3385)."""
    return resolve_model("classify", "ATHENAEUM_CLASSIFY_MODEL", DEFAULT_CLASSIFY_MODEL, config)


#: The page-size invariant's threshold (issue athenaeum#1182). Atomic pages must
#: not be merged into indefinitely. Corpus shape (23,534 pages,
#: non-``_``-prefixed ``*.md``, re-measured 2026-08-30): median 1,544 bytes,
#: p75 1,751, p90 2,061, p99 8,468 -- only 84 pages (0.36%) exceed the
#: 20,000-char merge-input window (:data:`athenaeum.tiers._MAX_EXISTING_
#: BODY_CHARS`). That shape is an atomic-page corpus with 84 anomalies, not
#: a corpus with a legitimate large-document tail, so the threshold below is
#: picked from the DISTRIBUTION, not from the model's context window: well
#: under 20,000 AND comfortably above p99, so it catches genuine
#: unbounded-accretion anomalies without false-positiving on the ordinary
#: corpus. 10,000 sits ~18% above p99 (8,468 -> some headroom for ordinary
#: variance in the top percentile) and at exactly half of the 20,000
#: merge-input window, so a future change to the window does not have to
#: chase this threshold, or vice versa.
#:
#: Single-sourced HERE (issue athenaeum#1657) rather than in
#: :mod:`athenaeum.tiers`, its original issue athenaeum#1182 home: both
#: :mod:`athenaeum.tiers` (``check_page_size_gate`` and friends) and
#: :mod:`athenaeum.name_structure`
#: (``merged_body_within_page_size_threshold``, issue athenaeum#1657's own new
#: production caller for it) need this resolver, and ``name_structure`` has
#: its own pre-existing (issue athenaeum#1577) reason it must never be
#: imported BY ``tiers`` -- so the resolver had to move rather than either
#: side importing the other, the SAME ``DEFAULT_CLASSIFY_MODEL`` /
#: issue athenaeum#640 precedent this file already carries a few lines up.
#: Re-imported into :mod:`athenaeum.tiers` and stays reachable as
#: ``athenaeum.tiers.DEFAULT_PAGE_SIZE_THRESHOLD_CHARS`` for backwards
#: compatibility.
DEFAULT_PAGE_SIZE_THRESHOLD_CHARS = 10_000


def resolve_page_size_threshold_chars(config: dict[str, Any] | None = None) -> int:
    """Resolve ``librarian.page_size_threshold_chars`` (issue athenaeum#1182).

    Mirrors :func:`athenaeum.tiers.resolve_mention_density_min_occurrences`'s
    validation contract exactly: must be ``>= 1`` (bool rejected as an int
    subclass, so ``page_size_threshold_chars: yes`` in yaml cannot silently
    become a threshold of 1); non-numeric, non-positive, missing, or bool
    values fall back to :data:`DEFAULT_PAGE_SIZE_THRESHOLD_CHARS`.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("page_size_threshold_chars")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
    return DEFAULT_PAGE_SIZE_THRESHOLD_CHARS


#: Issue athenaeum#2078 AC3: the body size above which a page-recompile
#: candidate is treated as most urgent -- ordered first
#: (:func:`athenaeum.page_recompile._candidate_sort_key`) and, while any
#: candidate remains over this ceiling, given the larger
#: ``opening_max_pages_per_run`` nightly budget instead of the steady-state
#: ``max_pages_per_run`` one (:func:`athenaeum.page_recompile_nightly.page_budget`,
#: issue athenaeum#2525's operator ruling). Originally the threshold
#: ``athenaeum split-oversize --auto`` (retired by issue athenaeum#2550)
#: split past WITHOUT per-page operator approval -- this knob outlived
#: that command. Four times :data:`DEFAULT_PAGE_SIZE_THRESHOLD_CHARS`: a
#: page this far past the 10,000-char invariant has outgrown any plausible
#: atomic form, whereas one just over it is a judgement call.
DEFAULT_OVERSIZE_HARD_CEILING_CHARS = 40_000


def resolve_oversize_hard_ceiling_chars(config: dict[str, Any] | None = None) -> int:
    """Resolve ``librarian.oversize_hard_ceiling_chars`` (issue athenaeum#2078).

    The body size above which a page-recompile candidate is treated as
    most urgent -- see :data:`DEFAULT_OVERSIZE_HARD_CEILING_CHARS`'s own
    comment for the current consumers. Same validation contract as
    :func:`resolve_page_size_threshold_chars`: must be ``>= 1`` (bool
    rejected as an int subclass); anything else falls back to
    :data:`DEFAULT_OVERSIZE_HARD_CEILING_CHARS`.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("oversize_hard_ceiling_chars")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
    return DEFAULT_OVERSIZE_HARD_CEILING_CHARS


#: Issue athenaeum#2540 AC3: the recompile applier refuses a structure-only
#: plan that would leave the parent page's own prose (its cited summary plus
#: every ``parent``-disposed unit, BEFORE the generated Sub-pages link list)
#: under this many characters — a parent reduced to "nothing but links" is
#: exactly the link-hub degradation athenaeum#2525's operator ruling forbids.
#: 200 chars is roughly one short paragraph: enough to require genuine prose
#: beyond a bare list of ``- [[uid|name]]`` rows, small enough that a
#: legitimately thin parent (a short cited summary, no ``parent`` units left)
#: still clears it.
DEFAULT_PAGE_RECOMPILE_MIN_PARENT_CHARS = 200


def resolve_page_recompile_min_parent_chars(config: dict[str, Any] | None = None) -> int:
    """Resolve ``librarian.page_recompile.min_parent_chars`` (issue athenaeum#2540 AC3).

    Only a yaml layer (no ``ATHENAEUM_*`` env override) — this is a per-corpus
    editorial judgement call, not a cost/behavior toggle an operator needs to
    flip from a shell one-off. Must be a non-negative, non-bool int; anything
    else (missing key/section, wrong type, negative) falls back to
    :data:`DEFAULT_PAGE_RECOMPILE_MIN_PARENT_CHARS`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                raw = section.get("min_parent_chars")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                    return raw
    return DEFAULT_PAGE_RECOMPILE_MIN_PARENT_CHARS


#: Issue athenaeum#2540 AC12: the fraction of ``page_size_threshold_chars``
#: above which ``name_structure`` must NOT propose folding a split-created
#: sub-page back into its parent. 0.5 -- a sub-page that, combined with its
#: parent, would already spend half the page-size budget is clearly not the
#: "one entity written down twice" shape ``name_structure``'s qualified-name
#: scan exists to catch; proposing that merge would just have the oversize
#: gate split it right back apart (the same oscillation
#: :func:`athenaeum.name_structure.merged_body_within_page_size_threshold`'s
#: own docstring already names as the thing to avoid).
DEFAULT_PAGE_RECOMPILE_REJOIN_FRACTION = 0.5


def resolve_page_recompile_rejoin_fraction(config: dict[str, Any] | None = None) -> float:
    """Resolve ``librarian.page_recompile.rejoin_fraction`` (issue athenaeum#2540 AC12).

    Only a yaml layer, same rationale as
    :func:`resolve_page_recompile_min_parent_chars`. Must be a positive,
    non-bool number ``<= 1.0``; anything else falls back to
    :data:`DEFAULT_PAGE_RECOMPILE_REJOIN_FRACTION`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                raw = section.get("rejoin_fraction")
                if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                    value = float(raw)
                    if 0.0 < value <= 1.0:
                        return value
    return DEFAULT_PAGE_RECOMPILE_REJOIN_FRACTION


# ---------------------------------------------------------------------------
# The nightly page-recompile phase's own knobs (issue athenaeum#2547, slice
# S6 of athenaeum#2525). The phase is ON by default; every knob below is how
# an operator bounds, narrows or switches it off. The TRIGGER threshold is
# NOT here -- it is the existing ``librarian.page_size_threshold_chars``
# (:func:`resolve_page_size_threshold_chars`), which is what decides whether
# a page is a candidate at all; these knobs only decide what the nightly
# phase does with the candidates that threshold already produced.
# ---------------------------------------------------------------------------

#: The nightly page-recompile phase's mode (issue athenaeum#2547 AC2), in
#: order of increasing effect:
#:
#: * ``off`` -- the phase returns immediately: no client is built and no
#:   model call is made. THE off switch for the whole pass.
#: * ``shadow`` -- plans are drafted and recorded in
#:   ``wiki/_page_recompiles.jsonl``, but no page is written and no decision
#:   item is raised.
#: * ``queue`` -- plans are drafted AND raised as ``page-recompile`` decision
#:   items for an operator to approve, partly approve or reject.
#: * ``auto`` -- THE DEFAULT (issue athenaeum#2549). A plan that is
#:   ``structure-only`` (:data:`athenaeum.page_recompile_plan.SCOPE_STRUCTURE_ONLY`)
#:   and passes every validation is applied in the nightly phase with no
#:   decision item, when :data:`PAGE_RECOMPILE_AUTO_APPLY_CLASSES`'
#:   ``auto_apply_class`` is ``structure-only`` (also the default). A
#:   cross-page plan is never auto-applied -- it is always queued, in every
#:   mode, the same interlock athenaeum#2548 built. With ``auto_apply_class:
#:   none``, ``auto`` queues everything, same as ``queue``.
PAGE_RECOMPILE_MODES: tuple[str, ...] = ("off", "shadow", "queue", "auto")

#: Issue athenaeum#2549: ``auto`` -- the operator ruling on athenaeum#2525 made
#: unattended structure-only recompiles the default install behaviour, relying
#: on the undo path rather than an operator's answer. ``queue`` (ask before
#: every write) and ``off`` are both still one yaml line away.
DEFAULT_PAGE_RECOMPILE_MODE = "auto"


def resolve_page_recompile_mode(config: dict[str, Any] | None = None) -> str:
    """Resolve ``librarian.page_recompile.mode`` (issues athenaeum#2547 AC2,
    athenaeum#2549 AC1).

    One of :data:`PAGE_RECOMPILE_MODES`. Env
    ``ATHENAEUM_PAGE_RECOMPILE_MODE`` > yaml
    ``librarian.page_recompile.mode`` > default
    :data:`DEFAULT_PAGE_RECOMPILE_MODE`.

    **An unknown value falls back to the default and logs a WARNING** (the
    AC asks for exactly this). Deliberately not a hard error: a typo in one
    optional key must not take the whole nightly run down. The fallback is
    the DEFAULT mode, not necessarily the most conservative one -- as of
    athenaeum#2549 that is ``auto``, which the operator ruling on
    athenaeum#2525 made the safe-by-construction choice: it only ever writes
    a ``structure-only`` plan that passed every validation, and every write
    is reversible with ``athenaeum recompile undo``. Case- and
    whitespace-insensitive, so ``Queue`` and `` queue `` resolve rather than
    warning.
    """
    raw: Any = os.environ.get("ATHENAEUM_PAGE_RECOMPILE_MODE")
    origin = "ATHENAEUM_PAGE_RECOMPILE_MODE"
    if raw is None:
        origin = "librarian.page_recompile.mode"
        if isinstance(config, dict):
            librarian_cfg = config.get("librarian")
            if isinstance(librarian_cfg, dict):
                section = librarian_cfg.get("page_recompile")
                if isinstance(section, dict):
                    raw = section.get("mode")
    if raw is None:
        return DEFAULT_PAGE_RECOMPILE_MODE
    if isinstance(raw, str):
        candidate = raw.strip().lower()
        if candidate in PAGE_RECOMPILE_MODES:
            return candidate
    logger.warning(
        "%s: unknown page-recompile mode %r; falling back to %r (valid: %s)",
        origin,
        raw,
        DEFAULT_PAGE_RECOMPILE_MODE,
        ", ".join(PAGE_RECOMPILE_MODES),
    )
    return DEFAULT_PAGE_RECOMPILE_MODE


#: The plan scopes the nightly phase may apply WITHOUT an operator answer
#: (issue athenaeum#2547 AC3). ``none`` applies nothing unattended;
#: ``structure-only`` (issue athenaeum#2549, the default) authorises the
#: phase to apply a validated ``structure-only`` plan itself, with no
#: decision item. A ``cross-page`` plan is never a member of either class's
#: authorisation -- see :mod:`athenaeum.page_recompile_apply`'s approval
#: interlock, which this knob never bypasses.
PAGE_RECOMPILE_AUTO_APPLY_CLASSES: tuple[str, ...] = ("none", "structure-only")

#: Issue athenaeum#2549: ``structure-only``. The operator ruling on
#: athenaeum#2525 draws the unattended-write line at "touches no other
#: page" -- exactly the scope :func:`athenaeum.page_recompile_plan.classify_plan_scope`
#: already computes, and exactly the scope the applier already lets apply
#: with no verdict at all (see ``write_apply``'s own docstring). ``none``
#: still switches every plan back to the queue.
DEFAULT_PAGE_RECOMPILE_AUTO_APPLY_CLASS = "structure-only"


def resolve_page_recompile_auto_apply_class(config: dict[str, Any] | None = None) -> str:
    """Resolve ``librarian.page_recompile.auto_apply_class`` (issues
    athenaeum#2547 AC3, athenaeum#2549 AC1).

    One of :data:`PAGE_RECOMPILE_AUTO_APPLY_CLASSES`. Same env > yaml >
    default precedence and same warn-and-fall-back-to-the-default contract
    as :func:`resolve_page_recompile_mode`.

    **Read AND acted on, as of athenaeum#2549**: in mode ``auto``
    (:func:`resolve_page_recompile_mode`), :mod:`athenaeum.page_recompile_nightly`
    applies a plan unattended only when this resolves to ``structure-only``
    AND the plan's own :attr:`~athenaeum.page_recompile_plan.RecompilePlan.scope`
    is :data:`~athenaeum.page_recompile_plan.SCOPE_STRUCTURE_ONLY` -- this
    knob narrows which plans the phase MAY apply; it never widens what a
    plan's own scope already permits, and a ``cross-page`` plan is queued
    regardless of its value.
    """
    raw: Any = os.environ.get("ATHENAEUM_PAGE_RECOMPILE_AUTO_APPLY_CLASS")
    origin = "ATHENAEUM_PAGE_RECOMPILE_AUTO_APPLY_CLASS"
    if raw is None:
        origin = "librarian.page_recompile.auto_apply_class"
        if isinstance(config, dict):
            librarian_cfg = config.get("librarian")
            if isinstance(librarian_cfg, dict):
                section = librarian_cfg.get("page_recompile")
                if isinstance(section, dict):
                    raw = section.get("auto_apply_class")
    if raw is None:
        return DEFAULT_PAGE_RECOMPILE_AUTO_APPLY_CLASS
    if isinstance(raw, str):
        candidate = raw.strip().lower()
        if candidate in PAGE_RECOMPILE_AUTO_APPLY_CLASSES:
            return candidate
    logger.warning(
        "%s: unknown page-recompile auto-apply class %r; falling back to %r "
        "(valid: %s)",
        origin,
        raw,
        DEFAULT_PAGE_RECOMPILE_AUTO_APPLY_CLASS,
        ", ".join(PAGE_RECOMPILE_AUTO_APPLY_CLASSES),
    )
    return DEFAULT_PAGE_RECOMPILE_AUTO_APPLY_CLASS


def _page_recompile_budget_value(raw: Any, default: int) -> int:
    """*raw* as a positive int, else *default*.

    The ONE validation contract every athenaeum#2547 budget key shares, and
    deliberately the SAME one :func:`resolve_page_size_threshold_chars`
    uses (that AC's own wording: "each validated like
    ``librarian.page_size_threshold_chars``"): must be an ``int`` that is
    not a ``bool`` -- ``max_pages_per_run: yes`` in yaml must not silently
    become a budget of 1 -- and must be ``>= 1``. Anything else (``None``
    for a missing key, wrong type, zero, negative) falls back to *default*.

    Takes the already-looked-up VALUE, not the config dict and a key name.
    Each of the five resolvers below therefore spells its own
    ``librarian`` / ``page_recompile`` / leaf lookup out in its own body,
    the way the three ``page_recompile`` resolvers directly above already
    do, and only the validation is shared. That is not duplication for its
    own sake: ``tests/test_config_resolver_parity_generic.py`` reconstructs
    a resolver's yaml nesting from the string literals in its OWN body
    (following a private helper only one level, and then only as a flat
    literal list whose order it has to guess), so a resolver that hides its
    section literals behind a delegating helper reads to that gate as a
    resolver whose yaml key is dead.

    Note that ``0`` is NOT how the pass is disabled -- it falls back to the
    default like any other invalid value. ``mode: off``
    (:func:`resolve_page_recompile_mode`) is the off switch.
    """
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return default


#: Issue athenaeum#2547 AC4: the STEADY per-run page budget -- 3, the figure
#: the operator ruling on athenaeum#2525 names for a corpus whose
#: over-ceiling backlog has been cleared.
DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN = 3


def resolve_page_recompile_max_pages_per_run(config: dict[str, Any] | None = None) -> int:
    """Resolve ``librarian.page_recompile.max_pages_per_run`` (issue
    athenaeum#2547 AC4): how many pages the nightly phase may PLAN in one
    run once no candidate is over the hard ceiling.

    Validated by :func:`_page_recompile_budget_value`; default
    :data:`DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                return _page_recompile_budget_value(
                    section.get("max_pages_per_run"), DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN
                )
    return DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN


#: Issue athenaeum#2547 AC4: the OPENING per-run page budget -- 10, larger
#: than the steady 3 for exactly as long as the corpus still holds a
#: candidate over ``librarian.oversize_hard_ceiling_chars`` (the operator
#: ruling on athenaeum#2525: "the budget is larger at first until the
#: over-ceiling backlog is cleared and then 3 pages a run, both
#: configurable").
DEFAULT_PAGE_RECOMPILE_OPENING_MAX_PAGES_PER_RUN = 10


def resolve_page_recompile_opening_max_pages_per_run(
    config: dict[str, Any] | None = None,
) -> int:
    """Resolve ``librarian.page_recompile.opening_max_pages_per_run`` (issue
    athenaeum#2547 AC4): the per-run page budget used while ANY candidate is
    over the hard ceiling.

    Validated by :func:`_page_recompile_budget_value`; default
    :data:`DEFAULT_PAGE_RECOMPILE_OPENING_MAX_PAGES_PER_RUN`. Once no
    over-ceiling candidate remains, the steady
    :func:`resolve_page_recompile_max_pages_per_run` applies instead -- the
    switch is a property of the corpus, not a second knob.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                return _page_recompile_budget_value(
                    section.get("opening_max_pages_per_run"),
                    DEFAULT_PAGE_RECOMPILE_OPENING_MAX_PAGES_PER_RUN,
                )
    return DEFAULT_PAGE_RECOMPILE_OPENING_MAX_PAGES_PER_RUN


#: Issue athenaeum#2547 AC4: the per-run ceiling on how many characters of
#: PAGE BODY the phase may feed to a model. 200,000 -- the steady 3-page
#: budget with every page at the default hard ceiling of 40,000 chars is
#: 120,000, so this clears the documented steady worst case with headroom
#: for a corpus whose ceiling is set higher, while still refusing a
#: pathological run. The issue fixes no figure for this key, so this is a
#: reversible default: lower it to spend less per night, raise it to let
#: the opening budget run at full width.
DEFAULT_PAGE_RECOMPILE_MAX_INPUT_CHARS_PER_RUN = 200_000


def resolve_page_recompile_max_input_chars_per_run(
    config: dict[str, Any] | None = None,
) -> int:
    """Resolve ``librarian.page_recompile.max_input_chars_per_run`` (issue
    athenaeum#2547 AC4): the per-run total of candidate page-body characters
    the phase may plan over.

    Checked BEFORE each page's first model call, against that page's own
    body size, so it is a real pre-spend gate rather than an after-the-fact
    report. A page that does not fit the remaining allowance is counted
    ``skipped_budget`` and costs nothing.

    Validated by :func:`_page_recompile_budget_value`; default
    :data:`DEFAULT_PAGE_RECOMPILE_MAX_INPUT_CHARS_PER_RUN`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                return _page_recompile_budget_value(
                    section.get("max_input_chars_per_run"),
                    DEFAULT_PAGE_RECOMPILE_MAX_INPUT_CHARS_PER_RUN,
                )
    return DEFAULT_PAGE_RECOMPILE_MAX_INPUT_CHARS_PER_RUN


#: Issue athenaeum#2547 AC4: the per-run ceiling on the phase's OWN model
#: calls, counted against the run-level ``librarian.max_api_calls`` budget
#: (the phase increments the same run-level ``TokenUsage``, so its calls are
#: never invisible to the run's own ceiling). 40 -- one page at the default
#: hard ceiling costs at most ~4 calls (two labelling chunks of eight units,
#: one plan, one verify), so 40 covers the opening 10-page budget at full
#: width. The issue fixes no figure for this key either, so this too is a
#: reversible default.
DEFAULT_PAGE_RECOMPILE_MAX_API_CALLS_PER_RUN = 40


def resolve_page_recompile_max_api_calls_per_run(
    config: dict[str, Any] | None = None,
) -> int:
    """Resolve ``librarian.page_recompile.max_api_calls_per_run`` (issue
    athenaeum#2547 AC4): how many model calls the nightly page-recompile
    phase may make in one run.

    Validated by :func:`_page_recompile_budget_value`; default
    :data:`DEFAULT_PAGE_RECOMPILE_MAX_API_CALLS_PER_RUN`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                return _page_recompile_budget_value(
                    section.get("max_api_calls_per_run"),
                    DEFAULT_PAGE_RECOMPILE_MAX_API_CALLS_PER_RUN,
                )
    return DEFAULT_PAGE_RECOMPILE_MAX_API_CALLS_PER_RUN


#: Issue athenaeum#2547 AC4: how many UNANSWERED ``page-recompile`` decision
#: items may stand before the phase stops raising new ones -- 5. A queue an
#: operator is not keeping up with must not keep growing: drafting a plan
#: nobody will read is spend with no outcome, so the phase makes no model
#: call at all once the cap is reached.
DEFAULT_PAGE_RECOMPILE_MAX_OPEN_ITEMS = 5


def resolve_page_recompile_max_open_items(config: dict[str, Any] | None = None) -> int:
    """Resolve ``librarian.page_recompile.max_open_items`` (issue
    athenaeum#2547 AC4).

    Validated by :func:`_page_recompile_budget_value`; default
    :data:`DEFAULT_PAGE_RECOMPILE_MAX_OPEN_ITEMS`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                return _page_recompile_budget_value(
                    section.get("max_open_items"), DEFAULT_PAGE_RECOMPILE_MAX_OPEN_ITEMS
                )
    return DEFAULT_PAGE_RECOMPILE_MAX_OPEN_ITEMS


#: Issue athenaeum#2549 AC5: how many plans the ``auto`` phase may APPLY
#: unattended in one run -- separate from :data:`DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN`
#: (how many it may PLAN), because an operator who wants the pass to keep
#: drafting at the usual rate while applying more cautiously needs the two
#: to move independently. Defaults to the SAME figure as the steady per-run
#: page budget rather than a second hand-picked number: the operator ruling
#: on athenaeum#2525 names no distinct figure for this knob, and "as many
#: unattended writes as pages planned, by default" is the reading that adds
#: no new behaviour of its own on an unconfigured install.
DEFAULT_PAGE_RECOMPILE_MAX_AUTO_APPLIES_PER_RUN = DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN


def resolve_page_recompile_max_auto_applies_per_run(
    config: dict[str, Any] | None = None,
) -> int:
    """Resolve ``librarian.page_recompile.max_auto_applies_per_run`` (issue
    athenaeum#2549 AC5): how many plans the nightly phase may APPLY
    unattended in one run, in mode ``auto``.

    A structure-only plan that would otherwise auto-apply but finds this
    bound already spent in the current run is neither applied nor queued
    (:data:`~athenaeum.page_recompile_plan.SCOPE_STRUCTURE_ONLY` plans under
    ``auto_apply_class: structure-only`` are never queued, by the same
    reasoning :func:`resolve_page_recompile_auto_apply_class` gives) -- it
    waits for a later run, when the bound resets.

    Validated by :func:`_page_recompile_budget_value`; default
    :data:`DEFAULT_PAGE_RECOMPILE_MAX_AUTO_APPLIES_PER_RUN`.
    """
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            section = librarian_cfg.get("page_recompile")
            if isinstance(section, dict):
                return _page_recompile_budget_value(
                    section.get("max_auto_applies_per_run"),
                    DEFAULT_PAGE_RECOMPILE_MAX_AUTO_APPLIES_PER_RUN,
                )
    return DEFAULT_PAGE_RECOMPILE_MAX_AUTO_APPLIES_PER_RUN


#: Issue athenaeum#2549 AC8: no page ``type:`` is exempted from unattended
#: apply by default -- an operator opts a type OUT explicitly, rather than
#: having to opt every type IN.
DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES: tuple[str, ...] = ()


def resolve_page_recompile_never_auto_types(
    config: dict[str, Any] | None = None,
) -> tuple[str, ...]:
    """Resolve ``librarian.page_recompile.never_auto_types`` (issue
    athenaeum#2549 AC8): page ``type:`` values (:func:`athenaeum.models.resolve_page_type`)
    whose plans always go to the queue, never the unattended applier,
    regardless of ``mode``/``auto_apply_class`` or the plan's own scope.

    Yaml only, like :func:`resolve_model_rates` and
    :func:`resolve_storage_routes` -- a whole list of operator-named
    types is not the single scalar the ``ATHENAEUM_*`` env convention fits.
    A non-list value, or a non-dict ``page_recompile`` section, resolves to
    :data:`DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES`; a non-string or blank
    entry within an otherwise-valid list is dropped rather than rejecting
    the whole list, the same per-entry tolerance
    :func:`resolve_storage_routes` already applies to its own list values.
    """
    if not isinstance(config, dict):
        return DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES
    librarian_cfg = config.get("librarian")
    if not isinstance(librarian_cfg, dict):
        return DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES
    section = librarian_cfg.get("page_recompile")
    if not isinstance(section, dict):
        return DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES
    raw = section.get("never_auto_types")
    if not isinstance(raw, list):
        return DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES
    return tuple(
        entry.strip() for entry in raw if isinstance(entry, str) and entry.strip()
    )


def resolve_model_rates(
    config: dict[str, Any] | None,
) -> dict[str, tuple[float, float]]:
    """Resolve the per-MTok pricing table from ``athenaeum.yaml``'s ``pricing:``
    section (issue athenaeum#783).

    ``pricing.<prefix>: [input_usd_per_mtok, output_usd_per_mtok]`` — the SAME
    longest-prefix-match convention :func:`athenaeum.models._rates_for_model`
    already uses for the code-default table (issue athenaeum#247), so a dated model id
    (``claude-sonnet-4-6-20260301``) still resolves via the shortest prefix
    that matches. Only a yaml layer exists for this knob — no env-var
    override (a whole pricing TABLE is not the single scalar the existing
    ``ATHENAEUM_*`` env convention fits) and, deliberately, no per-prefix code
    default merged in HERE: this function returns EXACTLY what
    ``athenaeum.yaml`` says, nothing more. See
    :func:`athenaeum.models.configure_model_rates` for what an empty return
    does at the call site (falls back to the code-default table WHOLESALE,
    not per missing prefix) and the athenaeum#783 issue's "Design decision" for why a
    per-prefix merge (yaml overlaying the code table, which stays the floor
    for anything yaml omits) was rejected: an omission in yaml would keep
    silently reading the code default — the invisible second source of truth
    the athenaeum#783 startup preflight (:func:`preflight_model_rates`) exists to kill
    for a model a run actually resolves to.

    Schema contract (athenaeum#783 "Schema note for the implementer"): **one rate per
    prefix, no mode dimension.** A prefix key cannot express a time-boxed
    promo rate (Sonnet 5's introductory $2/$10 through 2026-08-31 — Occam
    decision 2026-07-31, deliberately not encoded: a prefix-keyed rate cannot
    expire, so a promo would go silently wrong the day it ends) or a
    per-request-mode rate (Opus 5's ``speed: "fast"`` $10/$50 — athenaeum does
    not use fast mode). Both are explicitly out of scope for athenaeum#783; if either is
    ever needed, it is a schema change here (e.g. a mode-keyed sub-block), not
    a workaround layered on top of this function.

    Malformed entries WARN and are REJECTED (excluded from the returned
    dict — treated as unset for that prefix), mirroring
    :func:`athenaeum.provider.resolve_max_tokens`'s malformed-override
    convention rather than inventing a new one: wrong arity (not exactly 2
    elements), a non-numeric element, a ``bool`` element (``bool`` is an
    ``int`` subclass — ``[true, false]`` must not silently become
    ``[1.0, 0.0]``), or a negative rate.
    """
    rates: dict[str, tuple[float, float]] = {}
    if not isinstance(config, dict):
        return rates
    pricing_cfg = config.get("pricing")
    if not isinstance(pricing_cfg, dict):
        return rates
    for prefix, raw in pricing_cfg.items():
        if not isinstance(prefix, str) or not prefix.strip():
            continue
        if (
            not isinstance(raw, list)
            or len(raw) != 2
            or any(isinstance(v, bool) for v in raw)
            or not all(isinstance(v, (int, float)) for v in raw)
        ):
            logger.warning(
                "Ignoring malformed pricing entry for %r: expected "
                "[input_usd_per_mtok, output_usd_per_mtok], got %r",
                prefix,
                raw,
            )
            continue
        input_rate, output_rate = float(raw[0]), float(raw[1])
        if input_rate < 0 or output_rate < 0:
            logger.warning(
                "Ignoring pricing entry for %r with a negative rate: %r",
                prefix,
                raw,
            )
            continue
        rates[prefix.strip()] = (input_rate, output_rate)
    return rates


def preflight_model_rates(resolved_models: Iterable[tuple[str, str]]) -> str | None:
    """Return a startup error message if any RESOLVED model has no per-MTok
    price, else ``None`` (issue athenaeum#783).

    Mirrors :func:`athenaeum.provider.preflight_provider`'s pattern: validate
    at startup and fail LOUDLY (rc 1) rather than letting an unpriced model
    silently resolve to the blended fallback at cost-calculation time — the
    direction that errs DOWNWARD and disarms a spend ceiling (the athenaeum#777
    Fable/Mythos incident under-reported spend 6.67x this exact way, before it
    was caught and fixed by hand).

    *resolved_models* is ``(knob, model_id)`` pairs — e.g.
    ``[("classify", "claude-haiku-4-5-20251001"), ("write", "claude-sonnet-5"),
    ...]`` — the model id each LLM-serving knob resolves to for THIS run,
    via that knob's own env > yaml > default precedence, unchanged. The
    CALLER assembles this list (this module must not import the L3+
    knob-resolver modules — ``tiers``, ``contradictions``, ``query_topics``,
    ``resolutions``, ``reasoning_tiers`` — per the module docstring's
    layering rule; see :func:`athenaeum.librarian._resolve_run_models`),
    normally right after calling :func:`athenaeum.models.configure_model_rates`
    so this check runs against the table the run will actually price against.

    Checks :func:`athenaeum.models.model_has_price` — a real longest-prefix
    match against the ACTIVE table with NO blended fallback — the same test
    a miss would otherwise (silently) fail at cost-calculation time.
    """
    unpriced = [
        (knob, model) for knob, model in resolved_models if model and not model_has_price(model)
    ]
    if not unpriced:
        return None
    detail = "; ".join(
        f"knob {knob!r} resolved to model {model!r} — set pricing.{model} "
        "(or a shorter matching prefix) in athenaeum.yaml"
        for knob, model in unpriced
    )
    return (
        "the following resolved model(s) have no per-MTok price and would "
        f"silently under-report spend via the blended fallback: {detail}. "
        "Refusing to start (issue athenaeum#783)."
    )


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
    from athenaeum.screening import (
        _ACCESS_RANK,
        VALID_MEDICAL_ACTIONS,
        ScreeningConfigError,
    )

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


def resolve_dimensions(config: dict[str, Any] | None) -> Any:
    """Resolve the ``dimensions:`` config block into a validated registry (athenaeum#714).

    Returns a :class:`athenaeum.dimensions.DimensionRegistry` — always
    non-empty: the six kernel dimensions (recorded-time, observed-time,
    valid-time, scope, subject, memory-class) are builtin and present
    regardless of config. ``dimensions:`` in ``athenaeum.yaml`` is a list of
    ADDITIONAL, deployment-declared dimensions (``engagement``, ``repo``,
    ``maturity``, ...) layered on top; a fresh install with no ``dimensions:``
    key gets the kernel-only registry, and ``athenaeum run`` behaves
    unchanged either way (nothing in the librarian pipeline consults a
    deployment dimension's ``applies_to`` unless one is declared).

    No env var: ``dimensions:`` is a structural block (a list of typed
    entries), not a scalar knob — there is no single value an env override
    could sensibly replace. Raises
    :class:`athenaeum.dimensions.DimensionRegistryError` on a malformed
    entry (unknown ``kind``/``null_means``/``state``, non-kebab-case name,
    duplicate name, an ``enum`` kind missing ``values``, or a name colliding
    with a kernel dimension) — a mis-declared dimension is a real config
    error, not something to silently drop, matching ``resolve_screening``'s
    fail-loud posture for a structural (not scalar) knob.
    """
    from athenaeum.dimensions import DimensionRegistryError, build_registry

    raw = config.get("dimensions") if isinstance(config, dict) else None
    try:
        return build_registry(raw)
    except DimensionRegistryError:
        raise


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
    :func:`write_dimensions_config`'s own "every comment elsewhere in the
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


def render_dimensions_yaml_block(dimensions_config: list[dict[str, Any]]) -> str:
    """Render *dimensions_config* (a list of raw ``dimensions:`` entries) as
    the top-level YAML block athenaeum.yaml carries under the ``dimensions:``
    key — a trailing newline, no leading blank line.

    Deep-copied via ``yaml.safe_dump``'s own serialization (never a shared
    mutable default), so a caller mutating the input list after this call
    cannot retroactively change what was rendered.
    """
    if not dimensions_config:
        return "dimensions: []\n"
    body = yaml.safe_dump(
        {"dimensions": dimensions_config},
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )
    return body


def write_dimensions_config(knowledge_dir: Path, dimensions_config: list[dict[str, Any]]) -> Path:
    """Write *dimensions_config* back into ``<knowledge_dir>/athenaeum.yaml``'s
    top-level ``dimensions:`` key (issue athenaeum#2016), surgically — every
    OTHER key and every comment elsewhere in the file is left byte-identical.

    There is no existing "rewrite one key of athenaeum.yaml" helper in this
    codebase to reuse: ``_cmd_authority.py`` / ``_cmd_memory_class.py`` (the
    two config-adjacent ``_cmd_*.py`` commands with an ``--apply`` write
    path) mutate WIKI PAGE frontmatter, never ``athenaeum.yaml`` itself, and
    ``rule_proposals.approve_rule_proposal`` writes a SEPARATE file under
    ``rules/``, not back into the config. A ``yaml.safe_load`` ->
    ``yaml.safe_dump`` round trip of the WHOLE file was considered and
    REJECTED: this repo has no comment-preserving YAML writer dependency
    (only ``pyyaml``, not ``ruamel.yaml`` — see ``pyproject.toml``), and
    ``athenaeum init``'s own ``_DEFAULT_CONFIG_CONTENT`` is heavily commented;
    a whole-file round trip would silently strip every comment in the
    operator's config on the very first dimension ratification. This
    function instead edits ONLY the ``dimensions:`` block's own line span
    (:func:`_find_top_level_block`), appending a new block at EOF when the
    key is absent or only present in commented-out example form.

    Validates *dimensions_config* via :func:`athenaeum.dimensions.build_registry`
    BEFORE writing anything — a malformed entry fails loudly here, never
    reaching disk (propagates :class:`athenaeum.dimensions.DimensionRegistryError`).
    """
    from athenaeum.dimensions import build_registry

    build_registry(dimensions_config)  # fail loud before any write

    config_path = Path(knowledge_dir) / "athenaeum.yaml"
    text = local.read_config(knowledge_dir) or ""
    lines = text.splitlines(keepends=True)
    block = render_dimensions_yaml_block(dimensions_config)

    span = _find_top_level_block(lines, "dimensions")
    if span is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] = lines[-1] + "\n"
        new_text = "".join(lines)
        if new_text and not new_text.endswith("\n\n"):
            new_text += "\n" if new_text.endswith("\n") else "\n\n"
        new_text += block
    else:
        start, end = span
        new_text = "".join(lines[:start]) + block + "".join(lines[end:])

    local.write_config(knowledge_dir, new_text)
    return config_path


def write_owner_config(
    knowledge_dir: Path, *, uid: str, aliases: list[str] | None = None
) -> bool:
    """Record ``owner.uid`` and union *aliases* into ``athenaeum.yaml``'s
    top-level ``owner:`` block (issue athenaeum#2652), surgically.

    Same single-block edit as :func:`write_dimensions_config`: only the live
    ``owner:`` block's own line span is replaced (an absent block, or one
    present only as the commented example, is appended at EOF), so every
    comment and every other key elsewhere in the file stays byte-identical.
    Other keys INSIDE an existing ``owner:`` block (``google_contact``,
    ``emails``, ``asserter``) are carried through; only ``uid`` and
    ``aliases`` are touched. An already-set ``uid`` is never replaced, and an
    alias already present is not repeated, so a re-run is a no-op.

    Returns ``True`` when the file was written, ``False`` when it already
    held everything asked for (nothing is written in that case).
    """
    text = local.read_config(knowledge_dir) or ""
    lines = text.splitlines(keepends=True)
    span = _find_top_level_block(lines, "owner")

    current: dict[str, Any] = {}
    if span is not None:
        parsed = yaml.safe_load("".join(lines[span[0] : span[1]]))
        if isinstance(parsed, dict) and isinstance(parsed.get("owner"), dict):
            current = dict(parsed["owner"])

    updated = dict(current)
    if not str(updated.get("uid") or "").strip():
        updated["uid"] = uid
    existing = updated.get("aliases")
    merged = [str(a) for a in existing] if isinstance(existing, list) else []
    for alias in aliases or []:
        if alias.strip() and alias not in merged:
            merged.append(alias)
    if merged:
        updated["aliases"] = merged

    if updated == current:
        return False

    block = yaml.safe_dump(
        {"owner": updated}, sort_keys=False, allow_unicode=True, default_flow_style=False
    )
    if span is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] = lines[-1] + "\n"
        new_text = "".join(lines)
        if new_text and not new_text.endswith("\n\n"):
            new_text += "\n"
        new_text += block
    else:
        new_text = "".join(lines[: span[0]]) + block + "".join(lines[span[1] :])
    local.write_config(knowledge_dir, new_text)
    return True


def _find_dimension_entry_index(entries: list[Any], dimension_name: str) -> int | None:
    """Index of the ``dimensions:`` list entry named *dimension_name*, or
    ``None``. Used by :func:`restore_operator_dimension`.
    """
    for i, entry in enumerate(entries):
        if isinstance(entry, dict) and entry.get("name") == dimension_name:
            return i
    return None


def restore_operator_dimension(knowledge_dir: Path, dimension_name: str) -> dict[str, Any]:
    """Reverse a retirement end to end (issue athenaeum#2016): ``RETIRED`` ->
    ``BACKFILL`` on the registry entry, written back to ``athenaeum.yaml``.

    Never touches a page's coordinate — un-retiring restores the REGISTRY
    entry only; nulled coordinates are never resurrected (see
    :func:`athenaeum.dimensions.restore_dimension`'s own docstring). Raises
    :class:`athenaeum.dimensions.DimensionRegistryError` for an unknown
    dimension name.
    """
    from athenaeum.dimensions import (
        DimensionRegistryError,
        parse_dimension_entry,
        restore_dimension,
    )

    cfg = _load_config_from_disk(knowledge_dir)
    entries = list(cfg.get("dimensions") or [])
    idx = _find_dimension_entry_index(entries, dimension_name)
    if idx is None:
        raise DimensionRegistryError(
            f"dimension {dimension_name!r} is not declared in athenaeum.yaml's dimensions: list"
        )

    dim = parse_dimension_entry(entries[idx])
    restored = restore_dimension(dim)

    new_entry = dict(entries[idx])
    new_entry["state"] = restored.state
    entries[idx] = new_entry
    write_dimensions_config(knowledge_dir, entries)

    return {"name": dimension_name, "state": restored.state}


_DEFAULT_CONFIG_CONTENT = """\
# Athenaeum sidecar configuration
# See https://github.com/Kromatic-Innovation/athenaeum for docs.

# Toggle per-turn auto-recall (UserPromptSubmit hook).
# When false, the hook exits immediately — recall is only via explicit MCP tool calls.
auto_recall: true

# Search backend for recall queries: "vector" (hybrid semantic + FTS5, the
# default) or "fts5" (keyword only, the opt-out).
# vector: Chromadb with local embeddings, fused with FTS5 via reciprocal-rank
#   fusion (recall.hybrid, default on). Requires: pip install athenaeum[vector]
#   -- a default install without it degrades to fts5 (both for recall
#   queries and for `reindex`/`session-end`) with one logged warning, no
#   traceback.
# fts5: SQLite FTS5 with BM25 ranking and porter stemming. No extra
#   dependencies. Set search_backend: fts5 to opt out of vector.
search_backend: vector

# Vector backend settings (used when search_backend: vector, or as the
# fallback-warning message's install hint when chromadb is missing)
# vector:
#   provider: chromadb
#   collection: wiki

# Serve-time read-scope audience (issue athenaeum#312). Pins the MCP `serve` process
# (and `athenaeum recall`) to a RESTRICTED read scope so a secondary agent or
# scheduled routine can recall operational knowledge but never PII /
# confidential / financial pages. Values are OPAQUE role/group ids the operator
# maps onto their external RBAC (a Microsoft AD group, an app role, a routine
# name). A restricted caller receives a page only when it is `access: open`
# (world-readable) OR carries an `audience:` list granting one of these roles;
# untagged and confidential/personal pages are withheld. UNSET / empty = owner
# = full access, so existing single-user installs are unchanged. Precedence:
# `serve --audience` flag > ATHENAEUM_AUDIENCE env > this key > owner.
# serve:
#   audience:
#     - operations
#     - support-bot

# Intake screening at remember() time (issue athenaeum#320). The write-side complement
# to athenaeum#312's read-time scoping: classifies sensitive raw intake and stamps a
# read-time `access:` label BEFORE the append-only write, so recall never
# surfaces regulated content to a restricted caller. UNSET / empty = no
# screening (existing installs unchanged). This first slice screens `medical`
# only. Action values: `label_restrict` (store but stamp `access:`, default
# `personal`), `off` (skip). `drop` is reserved for future pure-secret
# categories and is rejected as a config error here (medical is label-first,
# never dropped). Per-category action precedence:
# ATHENAEUM_SCREEN_MEDICAL env > this file > default (off).
# screening:
#   medical:
#     action: label_restrict   # label_restrict | off   (default: off)
#     access: personal         # access level stamped when action=label_restrict

# Dimension registry (issue athenaeum#714). Athenaeum ships the six KERNEL
# dimensions (recorded-time, observed-time, valid-time, scope, subject,
# memory-class) unconditionally — they need no config. `dimensions:` here
# declares ADDITIONAL, deployment-specific axes on top; UNSET = kernel-only
# (existing installs unchanged). See docs/reference/configuration.md's "Dimension
# registry" section for the full field reference.
# dimensions:
#   - name: engagement          # kebab-case, unique; must not collide with a
#                                # kernel dimension name
#     kind: identity             # interval | hierarchy | enum | identity
#     null_means: unknown        # universal | unknown
#     separates: true            # separator (may yield DISTINCT) vs sequencer
#     applies_to:                # selector bounding which claims carry this
#       memory_class: [entity]   # axis; {} / omitted = applies to every claim
#     state: backfill            # backfill | enforced | retired
#     origin: operator           # builtin | operator | proposed:<id>
#     since: 2026-08-01

# Workspace owner identity (issue athenaeum#263). Designates the single canonical
# person this knowledge base belongs to so the librarian keeps the owner a
# singleton instead of fragmenting across commit-authorship / footnote
# fragments and a parallel ``user_*`` alias family. ENTIRELY OPTIONAL — when
# unset, every owner-aware behavior (person auto-bind, owner dedup join keys,
# ``user_*`` reference routing) is inert. Set no personal identity in source;
# only the operator's athenaeum.yaml carries it.
#   uid: canonical owner person UID. Owner fragments auto-bind (merge) into
#     this page rather than persisting standalone.
#   google_contact: owner Google contact id; two person pages sharing it are
#     treated as duplicates.
#   aliases: optional name/handle aliases (display names, git author emails,
#     ``user_*`` handles). Pages whose name/handle/process-context author
#     matches an alias auto-bind to the owner. The ``user_*`` namespace is
#     always treated as an owner alias when an owner is configured. Name
#     aliases must be FULL names (>=2 tokens) — a single-token alias is
#     ignored for name matching so it cannot absorb every same-named stranger.
#   emails: optional list of the owner's OWN mailbox addresses. NOT a match
#     signal — it is an exclusion list. The person merge refuses to union one
#     of these onto a page that is not the owner's, so a contaminated import
#     fragment cannot attribute the operator's mailbox to an unrelated
#     contact (issue athenaeum#1739).
#   bridge_memory_types: auto-memory ``memory_type`` values whose notes are
#     also routed to the owner's page (default ["user"]; [] disables). A
#     routed note is bridged into the entity tier once per content and only
#     the owner's page can be edited from it. Needs ``uid``.
# owner:
#   uid: <owner-person-uid>
#   google_contact: people/<google-contact-id>
#   aliases:
#     - <your_user_handle>
#     - <Your Name>
#   emails:
#     - <you@example.com>

# Person dedup join keys (issue athenaeum#269). The merge always dedups on the
# generic ``google_contact`` field. Operators whose contacts carry the
# same Google contact id under additional namespace-specific field names
# can list those EXTRA field names here so the merge coalesces them too.
# Unset = dedup on ``google_contact`` only. Keep no personal contact
# namespace literal in source; only the operator's athenaeum.yaml carries it.
# dedupe:
#   google_contact_keys:
#     - google_contact_<namespace>

# Recall configuration.
# extra_intake_roots: additional directories (resolved relative to the
# knowledge root, or absolute) that the index build will scan recursively alongside
# wiki/. Intended for agent-written raw memory trees. An absolute entry must be an
# existing directory, or loading this file fails; it is read through the store, read
# only. Set to [] to
# disable and restrict recall to the compiled wiki only.
# recall:
#   extra_intake_roots:
#     - raw/auto-memory

# Librarian pipeline configuration.
# cluster_threshold: cosine cutoff for auto-memory clustering (C2,
#   issue athenaeum#196). Higher = tighter clusters; 0.55 is tuned against the
#   near-duplicate clustering fixture.
# cluster_output: canonical JSONL output path (relative to knowledge
#   root). Each run also writes a timestamped sibling and atomically
#   replaces this path.
# rotation_retention: number of timestamped cluster-report rotations to
#   keep; older ones are pruned after each run (issue athenaeum#311). Rotations are
#   debugging artifacts, not recovery-critical (recovery is git-based).
#   Precedence: ATHENAEUM_ROTATION_RETENTION env, then this key, then 30.
#   0 (or negative) disables pruning (keep all).
# max_files: per-run intake batch size — stop after processing this many
#   raw files (issue athenaeum#232). Precedence: --max-files CLI flag, then
#   ATHENAEUM_MAX_FILES env, then this key, then 50.
# batch_mode: submit tier-2/tier-3 LLM calls via the Anthropic Messages
#   Batch API at a 50% token discount (issue athenaeum#236). Latency-tolerant:
#   most batches finish within an hour, 24h worst case — intended for the
#   nightly run. Precedence: --batch-mode CLI flag, then
#   ATHENAEUM_BATCH_MODE env, then this key, then off.
# batch: PER-KNOB batch selection (issue athenaeum#1175), under this
#   `librarian:` parent — deliberately NOT a new `llm.batch`, because batch
#   is a property of how the librarian RUN is executed, not of the LLM
#   routing layer, and it must fall back to `librarian.batch_mode`.
#     librarian:
#       batch:
#         classify: false
#         write: true
#   Only `classify` and `write` are ever batched. An absent knob key falls
#   back to the resolved `batch_mode`, so a config that sets only
#   `batch_mode` is unchanged. A knob set here turns the run into a batch run
#   even when `batch_mode` is off — but `--no-batch-mode` remains a hard off
#   that no yaml key can defeat. Setting a NON-batchable knob to true is a
#   config error (the run refuses), not a silent no-op.
# retire: move-then-retire of raw auto-memory (issue athenaeum#261). DEFAULT ON.
#   When on, `athenaeum run` MOVES non-contradictory raw/auto-memory facts
#   into their wiki entry and `git rm`s the raw (recovery is git-only).
#   Set false to disable; the --no-retire CLI flag overrides to off. See
#   README "Data lifecycle & upgrade impact".
# ephemeral_scopes: glob patterns (matched against the auto-memory scope
#   DIRECTORY NAME) for inherently-throwaway operational scopes whose
#   intake must NEVER become a durable wiki/auto-*.md page (issue athenaeum#278).
#   A raw file in a matching scope -- or one carrying an explicit
#   `ephemeral: true` frontmatter flag -- is dropped before clustering.
#   Setting this key REPLACES the built-in defaults
#   (*hestia-routine*, *var-folders*, *private-tmp*, *-cctest-*); an empty
#   list disables scope-based dropping. Same set drives `athenaeum
#   auto-memory prune`.
# operational_markers: optional lower-cased content substrings for
#   operational families (issue athenaeum#278). CONSERVATIVE: the classifier drops
#   an intake on markers ONLY when >= 2 distinct markers are present, so a
#   single incidental word never clobbers a legit note. DEFAULT-EMPTY.
#   Markers are SUBSTRING-matched: avoid <=3-char markers (e.g. "ci" would
#   match "decision"/"specific") -- prefer distinctive multi-word phrases.
# min_cluster_cohesion: cohesion floor that suppresses low-cohesion
#   cross-scope OVER-CLUSTERS (issue athenaeum#278). A cluster whose
#   cluster_centroid_score (mean intra-cluster cosine) is strictly below
#   this value AND which spans >= min_cluster_cohesion_scopes distinct
#   origin scopes is NOT materialized into wiki/auto-*.md; its raw members
#   stay in place (not retired) for a coherent cluster to absorb later.
#   DEFAULT 0.0 (OFF) -- the ~0.47 gap that separates over-clusters
#   (<=0.46) from coherent pages (>=0.5) is corpus-specific, so a baked-in
#   floor could mis-suppress on a different corpus. Recommended opt-in for
#   the reference corpus: 0.47.
# min_cluster_cohesion_scopes: minimum distinct origin_scopes a cluster
#   must span for the cohesion floor to apply (issue athenaeum#278). DEFAULT 4 --
#   observed over-clusters span 8-17 scopes, legitimate pages 1-3, so 4
#   sits in the clean margin and a low-cohesion single-/few-scope cluster
#   is never suppressed.
# max_merge_sources: merge-PROPOSAL fan-in cap (athenaeum#400, tightened athenaeum#421).
#   A propose_merge folding more than this many sources is suppressed before
#   it reaches wiki/_pending_merges.md (a merge proposal is a pairwise /
#   small-group refinement, not a mega-fold). DEFAULT 5 (active); env
#   ATHENAEUM_MAX_MERGE_SOURCES > this key > default; 0/negative disables.
# min_merge_confidence: optional merge-PROPOSAL resolver-confidence floor
#   (athenaeum#400). DEFAULT 0.0 (OFF); opt-in. env ATHENAEUM_MIN_MERGE_CONFIDENCE >
#   this key > default.
# wiki_dedupe_min_confidence: pair-cosine floor for wiki-dedupe `duplicate`
#   proposals (athenaeum#2080). DEFAULT 0.75. A duplicate verdict whose pair
#   cosine is below it is archived (`below_confidence_floor` in the dedupe
#   attribution snapshot) instead of queued. 0 disables. env
#   ATHENAEUM_WIKI_DEDUPE_MIN_CONFIDENCE > this key > default.
# page_warn_bytes: DEPRECATED (athenaeum#2536). Soft byte threshold for the
#   oversized-page bucketing the nightly run logs (athenaeum#310). Warn-only --
#   nothing is blocked or modified. `athenaeum status` no longer reports it
#   (athenaeum#3378). Precedence: ATHENAEUM_PAGE_WARN_BYTES env, then this
#   key, then 8192. Superseded by page_size_threshold_chars, which the split
#   machinery itself acts on; read the page-recompile backlog block in
#   `athenaeum status` instead.
# page_flag_bytes: DEPRECATED (athenaeum#2536). Louder byte threshold above
#   which a page is logged as a non-fatal WARNING during `athenaeum run`
#   (athenaeum#310) and reported by `athenaeum correct-notes`. Still warn-only
#   (the tier-3 merge body cap is separate and unchanged). Precedence:
#   ATHENAEUM_PAGE_FLAG_BYTES env, then this key, then 16384. Superseded by
#   oversize_hard_ceiling_chars; see page_warn_bytes.
# drain_warn_days: backlog-drain ETA threshold in days (issue athenaeum#470). At the
#   end of any run that leaves raw intake undrained (and in `athenaeum
#   status`), the advisor projects time-to-drain from OBSERVED throughput
#   (the athenaeum#378 spend ledger) and emits a WARNING naming the `athenaeum drain`
#   remedy only when the projection EXCEEDS this many days; below it stays
#   silent. Precedence: this key, then 3. bool/non-positive fall through.
# name_collision_automerge: auto-merge the UNAMBIGUOUS subset of collisions
#   the nightly name-collision scan finds (issue athenaeum#1170). DEFAULT FALSE, deliberately --
#   issue athenaeum#1170 was split from the one-time destructive repair sweep
#   over collisions ALREADY PRESENT in the operator's live corpus (issue
#   athenaeum#1246, ~operator-gated and blocked by this issue); shipping
#   auto-merge on by default would make the very next nightly run perform
#   that unattended sweep, defeating the split. An operator who sets this
#   true gets auto-merge of the unambiguous subset only -- an ambiguous
#   collision always queues for human review regardless -- and every
#   auto-merge is reversible via git by construction. See
#   resolve_name_collision_automerge_enabled. bool values only; anything
#   else falls through to false.
# librarian:
#   cluster_threshold: 0.55
#   cluster_output: raw/_librarian-clusters.jsonl
#   rotation_retention: 30
#   max_files: 50
#   batch_mode: false
#   batch:
#     classify: false
#     write: false
#   retire: true
#   live_session_guard: true
#   live_session_guard_quiet_window_seconds: 1800
#   ephemeral_scopes:
#     - "*hestia-routine*"
#     - "*var-folders*"
#     - "*private-tmp*"
#     - "*-cctest-*"
#   operational_markers: []
#   min_cluster_cohesion: 0.0
#   min_cluster_cohesion_scopes: 4
#   max_merge_sources: 5
#   min_merge_confidence: 0.0
#   unmarked_sentence_max_ratio: 0.5
#   page_warn_bytes: 8192
#   page_flag_bytes: 16384
#   drain_warn_days: 3
#   name_collision_automerge: false

# LLM provider selection (issue athenaeum#330). Chooses the backend the librarian
# compile path (tiers, contradiction detector, resolver) talks to.
#   api (default): the Anthropic SDK. Requires ANTHROPIC_API_KEY; params
#     (incl. prompt caching and the Batch API) pass through unchanged.
#   claude-cli: the operator's ambient Claude Code SUBSCRIPTION login, via
#     `claude -p --system-prompt ... --output-format json`. No API key and no
#     credential handling (same ambient-auth stance as the git-push path).
#     cache_control is stripped; batch mode is NOT supported (loud error);
#     token counts are recorded but estimated_cost_usd reports $0
#     (subscription-covered). Precedence: env ATHENAEUM_LLM_PROVIDER > this
#     key > api. See docs/reference/configuration.md "LLM provider selection".
# llm:
#   provider: api

# Model selection (issue athenaeum#232). Per knob: env var wins over the yaml key,
# which wins over the built-in default. Values are free-form model id
# strings passed to the Anthropic SDK.
# classify: Tier-2 classifier + C4 contradiction detector
#   (env: ATHENAEUM_CLASSIFY_MODEL).
# write: Tier-3 writer (env: ATHENAEUM_WRITE_MODEL).
# topic: recall query-topic extraction (env: ATHENAEUM_TOPIC_MODEL).
# resolve: contradiction resolver (env: ATHENAEUM_RESOLVE_MODEL).
# models:
#   classify: claude-haiku-4-5-20251001
#   write: claude-sonnet-5
#   topic: claude-haiku-4-5-20251001
#   resolve: claude-opus-5

# Per-MTok pricing table (issue athenaeum#783). UNLIKE the sections above, this
# block is ACTIVE (not commented out): athenaeum.yaml is the authoritative
# source for model pricing, and an unpriced model a run resolves to is a
# LOUD startup failure (exits non-zero, naming the model and this key) rather
# than a silent fall-through to the blended average — so a fresh install must
# ship priced correctly out of the box. Seeded here from the current
# athenaeum.models._MODEL_RATES_USD_PER_MTOK table (edit that constant, not
# this file, when a vendor price changes — this block is regenerated by
# write_default_config() from that single update site, never hand-copied).
# Each entry is ``<model-id-prefix>: [input_usd_per_mtok, output_usd_per_mtok]``,
# matched by LONGEST prefix so a dated id (e.g. claude-haiku-4-5-20251001)
# resolves to the right family. Schema contract: ONE rate per prefix, no mode
# dimension — a time-boxed promo rate or a per-request-mode rate (e.g.
# Opus 5 "fast" mode) cannot be expressed here by design; both are out of
# scope for athenaeum#783. Malformed entries (wrong arity, non-numeric, negative) warn
# and are ignored, same as every other yaml knob.
{{PRICING_YAML_BLOCK}}

# API spending limits (issue athenaeum#3372). A run stops when its estimated
# cost reaches max_usd_per_run, or when today's total reaches max_usd_per_day
# (the per-day limit needs the spend ledger, which is on by default). These
# are the shipped defaults; raise them if a first large import needs more.
# Set a key to null for no limit (ATHENAEUM_SPEND_MAX_USD_PER_RUN / _PER_DAY
# accept the word none or null in the environment).
spend:
  max_usd_per_run: 10.0
  max_usd_per_day: 20.0

# Opus-backed resolver caps (issue athenaeum#126).
# resolve_max_per_run: cap on resolver calls per ingest. Surplus contradictions
#   are escalated without a proposal (degraded mode). Default raised from
#   50 to 250 in issue athenaeum#187. Env override: ATHENAEUM_RESOLVE_MAX_PER_RUN.
# contradiction:
#   resolve_max_per_run: 250  # raised from 50 in athenaeum#187

# Contradiction resolver (issue athenaeum#126). See docs/design/auto-resolve.md for the
# full knob set (auto_apply, auto_apply_threshold, full_body_token_cap). The
# model used to propose a winner once Haiku flags a contradiction reads
# ``models.resolve`` (see the model block above); env override:
# ATHENAEUM_RESOLVE_MODEL.

# Pluggable storage-surface layer (issue athenaeum#429). Maps each entity class (the
# wiki frontmatter `type`) onto a STORAGE ADAPTER — a backing store + a corpus
# policy (embedded / recallable / merge_eligible). UNSET = every class uses the
# built-in `wiki-markdown-embedded` surface (the flat wiki/, full corpus
# participation) — byte-identical to pre-athenaeum#429 behavior. Two adapters ship built
# in and need no definition here: `wiki-markdown-embedded` (default) and
# `excluded` (a surface OUTSIDE wiki/, no embed/recall/merge — what athenaeum#427's PII
# surface consumes). Adding a surface is config + a mapping, no core change.
# NOTE: this is a STORAGE-surface adapter, NOT the source→raw-intake adapter of
# docs/extending/adapter-contract.md — different concept, opposite ends of the pipeline.
#
#   adapters:                      # custom adapters (built-ins are implicit)
#     contacts-excluded:
#       backing_store: markdown    # required
#       surface_root: contacts     # required; relative to knowledge root,
#                                  #   or absolute. Keep OUTSIDE wiki/ to be
#                                  #   excluded by construction.
#       corpus_policy:             # each key FAILS CLOSED (omitted => false)
#         embedded: false
#         recallable: false
#         merge_eligible: false
#   mapping:                       # entity `type` -> adapter name
#     pii: excluded                # route the pii class to the built-in surface
#   # routes: nothing is routed unless a rule says so. One rule per page type
#   # (or per page type + fields, or per sensitivity class); `to` is ONE location.
#   # A field rule's target must be a location marked `sensitive: true`.
#   #   routes:
#   #     - page_type: person            # fields omitted = the whole page type
#   #       to: [shared-notes]
#   #     - page_type: person
#   #       fields: [email, phone]       # these fields only, kept in a vault
#   #       to: [contacts-vault]
#   #     - sensitivity_class: secret    # where free-text values of this class go
#   #       to: [contacts-vault]
# storage:
#   history: git                   # git (default) | none: plain files, no repository
#                                  #   (`athenaeum init --no-history`); no restore point,
#                                  #   no undo, no history-based commands
#   git:
#     hooks_and_signing: false     # false (default): athenaeum's own git commands run with
#                                  #   hooks and commit/tag signing off; true: your own git
#                                  #   hooks and signing configuration applies
#   intake_roots:                  # outside folders a symlink under raw/ may lead to. Read
#     - link: raw/auto-memory/my-project   # only. Every other symlinked folder is refused.
#       target: /path/to/project/memory    # The first `athenaeum run` records the links it
#                                  #   finds, once; after that only listed ones are read
#                                  #   (`athenaeum doctor` names any that are not listed).
#   mapping:
#     pii: excluded

# Authority manifest (issue athenaeum#426). Maps authoritative LIVE sources (skill
# files, code paths, config) to the topics/slugs they own, so a memory that
# merely duplicates content a live source already owns can be detected and
# converted to a one-line pointer stub instead of persisting a full copy.
# Precedence: ATHENAEUM_AUTHORITY_MANIFEST env > this key > default
# `<knowledge_root>/authority-manifest.yaml`. See docs/extending/authority-manifest.md
# and `athenaeum authority --help`.
# librarian:
#   authority_manifest_path: authority-manifest.yaml
"""


def _render_pricing_yaml_block() -> str:
    """Render the code-default rate table as an active ``pricing:`` yaml
    block (issue athenaeum#783), for :func:`write_default_config`.

    Generated from :func:`athenaeum.models.default_model_rates` — the SAME
    literal a maintainer edits when a vendor price changes — never a
    hand-copied second list, so ``_DEFAULT_CONFIG_CONTENT``'s static
    surrounding prose stays the only thing anyone edits by hand.
    """
    lines = ["pricing:"]
    for prefix, (input_rate, output_rate) in default_model_rates().items():
        lines.append(f"  {prefix}: [{input_rate}, {output_rate}]")
    return "\n".join(lines)


def default_llm_provider_for_new_config() -> str:
    """One-time decision for a BRAND-NEW ``athenaeum.yaml`` (issue athenaeum#2367):
    which ``llm.provider`` a freshly-created config should select.

    Called ONLY by :func:`write_default_config`, at the moment a knowledge
    root is first scaffolded. An EXISTING config is never consulted by this
    function and never rewritten by its caller (``write_default_config``'s
    own ``config_path.exists()`` guard, unchanged) — every subsequent read
    of ``llm.provider`` goes through :func:`athenaeum.provider.resolve_provider`
    as always, which this function does not touch or duplicate.

    Deliberately NOT named ``resolve_*``: it reads no yaml key (there is no
    config file yet to read), so it would read as a dead-literal resolver to
    ``tests/test_config_resolver_parity_generic.py``'s generic enumeration —
    this is a one-time default-content DECISION, not a knob resolution.

    ``ANTHROPIC_API_KEY`` set -> ``"api"`` (today's default, unchanged — the
    2026-11-05 athenaeum#2307 ruling only changes the KEYLESS case). Unset AND
    a usable ``claude`` binary is already on ``PATH`` -> ``"claude-cli"``, so
    a brand-new user's first ``remember``/``recall`` works with zero setup.
    Neither a key nor a usable binary -> ``"api"`` (unchanged); ``athenaeum
    init`` and ``athenaeum doctor`` name the missing credential and its fix
    instead of this function raising or guessing (athenaeum#2367 AC5).

    The binary-presence check below DUPLICATES
    :func:`athenaeum.provider.preflight_provider`'s ``"claude-cli"`` branch
    byte-for-byte on purpose, rather than importing and calling it: this is
    an L2 module, and :mod:`athenaeum.provider` (L3) transitively imports
    :mod:`athenaeum.outbound_pii` -> :mod:`athenaeum.sensitivity` ->
    :mod:`athenaeum.config` (module scope, pre-existing) — so a
    ``config -> provider`` edge, even function-local/deferred, closes a real
    import cycle (proven: it broke
    ``tests/test_import_graph_acyclic.py::test_no_import_scc_outside_allowed_baseline``
    during review). ``local.which`` (``shutil.which`` / ``os.path.exists``)
    is a plain lookup either copy makes directly, so both read the SAME live state —
    there is no drift risk the way a cached/memoized value would carry one.
    """
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "api"
    binary = os.environ.get("ATHENAEUM_CLAUDE_CLI_BIN") or "claude"
    if local.which(binary) is not None:
        return "claude-cli"
    return "api"


def write_default_config(knowledge_dir: Path, *, history: str = "git") -> Path:
    """Write the default config file if it doesn't exist. Returns the path.

    ``history="none"`` (``athenaeum init --no-history``, athenaeum#3160) also
    writes an active ``storage.history: none`` block into the file it creates.
    An existing file is never touched, except the minimal marker a store opening writes
    (:data:`athenaeum.storage.local.STORE_MARKER_CONFIG`), which is replaced.
    """
    config_path = knowledge_dir / "athenaeum.yaml"
    if not local.probe(knowledge_dir).is_dir:
        # ``write_config`` creates missing parents; this function never has
        # (it used ``Path.write_text``), so a missing root still fails loudly.
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(config_path))
    # The marker a store opening writes (athenaeum#3646) sets nothing: it is replaced.
    if not local.probe(config_path).exists or local.is_config_marker(knowledge_dir):
        content = _DEFAULT_CONFIG_CONTENT.replace(
            "{{PRICING_YAML_BLOCK}}", _render_pricing_yaml_block()
        )
        if default_llm_provider_for_new_config() == "claude-cli":
            # Flip the shipped-commented-out example into an ACTIVE selection
            # (issue athenaeum#2367) -- the surrounding prose block (explaining
            # both values) stays exactly as written just above this literal.
            content = content.replace(
                "# llm:\n#   provider: api",
                "llm:\n  provider: claude-cli",
            )
        if importlib.util.find_spec("chromadb") is None:
            # athenaeum#3431: no `vector` extra, so write the backend that
            # works rather than one whose first `session-end` logs a fallback
            # warning. The yaml default (and an existing file) stay `vector`.
            content = content.replace(
                "\nsearch_backend: vector\n",
                "\n# Written as fts5 because the `vector` extra (chromadb) was not installed\n"
                "# when this file was created. After `pip install athenaeum[vector]`,\n"
                "# change it to `vector` for semantic search.\n"
                "search_backend: fts5\n",
                1,
            )
        if history == "none":
            content = content.rstrip("\n") + "\n\nstorage:\n  history: none\n"
        local.write_config(knowledge_dir, content)
    return config_path


def resolve_extra_intake_roots(
    knowledge_dir: Path,
    config: dict[str, Any] | None = None,
) -> list[Path]:
    """Resolve configured extra intake roots to absolute :class:`Path` values.

    Values under ``recall.extra_intake_roots`` that are relative are
    resolved against ``knowledge_dir``; absolute paths are passed through.
    Missing relative directories are dropped (with a warning) — a half-initialized
    knowledge base (no ``raw/auto-memory`` yet) should not break index
    rebuild. An absolute entry that is missing or is not a directory is an error
    when the configuration is loaded (:class:`StorageConfigError` naming the path),
    because each one is declared as an intake root the store reads, read only
    (no step is needed for a configuration that already names one). Returns an
    empty list when no extras are configured.
    """
    if config is None:
        config = _load_config_from_disk(knowledge_dir)

    recall_cfg = config.get("recall") or {}
    raw_roots = recall_cfg.get("extra_intake_roots") or []
    if not isinstance(raw_roots, list):
        return []

    resolved: list[Path] = []
    for item in raw_roots:
        if not isinstance(item, str) or not item.strip():
            continue
        candidate = Path(item)
        if not candidate.is_absolute():
            candidate = knowledge_dir / candidate
        candidate = candidate.expanduser()
        found = local.probe(candidate)
        if found.is_dir:
            resolved.append(found.resolved)
        else:
            logger.warning("extra_intake_root not found: %s", candidate)
    return resolved


def check_extra_intake_roots(config: dict[str, Any] | None) -> None:
    """Refuse a configured absolute ``recall.extra_intake_roots`` entry that is no directory.

    Each absolute entry (``~`` expanded) is declared as an intake root the store reads
    (athenaeum#3544), and a root that is missing or is not a directory cannot be. Raises
    :class:`StorageConfigError` naming the path, so a typo or an unmounted folder stops
    at configuration load instead of reading as an empty intake. A relative entry is
    unchanged: it stays under the knowledge directory, where a missing one only warns
    (:func:`resolve_extra_intake_roots`).
    """
    recall_cfg = config.get("recall") if isinstance(config, dict) else None
    entries = recall_cfg.get("extra_intake_roots") if isinstance(recall_cfg, dict) else None
    for item in entries if isinstance(entries, list) else []:
        if not isinstance(item, str) or not item.strip():
            continue
        expanded = os.path.expanduser(item.strip())
        if os.path.isabs(expanded) and not local.probe(expanded).is_dir:
            raise StorageConfigError(
                f"recall.extra_intake_roots: {expanded} cannot be declared as an intake "
                "root: it does not exist or is not a directory"
            )


def _resolve_glob_list(config: dict[str, Any] | None, key: str) -> list[str] | None:
    """Read a ``recall.<key>`` list of glob strings (issue athenaeum#348).

    Returns ``None`` when unset (the default — index everything) so callers
    can pass it straight through to the search backend, which treats ``None``
    as "no scoping". Non-string / blank entries are dropped.
    """
    if not isinstance(config, dict):
        return None
    recall_cfg = config.get("recall") or {}
    raw = recall_cfg.get(key)
    if not isinstance(raw, list):
        return None
    globs = [g for g in raw if isinstance(g, str) and g.strip()]
    return globs or None


def resolve_index_globs(
    config: dict[str, Any] | None,
) -> tuple[list[str] | None, list[str] | None]:
    """Resolve ``(include_globs, exclude_globs)`` for corpus scoping (issue athenaeum#348).

    COULD-tier footprint/relevance knob. Default (unset) returns
    ``(None, None)`` — index everything — because the Apollo contact wikis
    are legitimate name-recall targets and must stay indexed by default.
    """
    return (
        _resolve_glob_list(config, "include_globs"),
        _resolve_glob_list(config, "exclude_globs"),
    )


def resolve_embedding_model(config: dict[str, Any] | None) -> str | None:
    """Resolve the configured vector embedding model (issue athenaeum#315 seam).

    Returns ``None`` when unset so the VectorBackend uses its documented
    default (``all-MiniLM-L6-v2``) unchanged.
    """
    if not isinstance(config, dict):
        return None
    vector_cfg = config.get("vector") or {}
    if not isinstance(vector_cfg, dict):
        return None
    model = vector_cfg.get("embedding_model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return None


def resolve_authority_manifest_path(
    knowledge_dir: Path,
    config: dict[str, Any] | None = None,
) -> Path:
    """Resolve the authority manifest path (issue athenaeum#426).

    The authority manifest maps authoritative LIVE sources (skill files, code
    paths, config) to the topics/slugs they own, so the librarian can detect a
    memory that merely duplicates content a live source already owns. Mirrors
    the module's standard precedence (env > yaml > default), matching
    :func:`resolve_spend_ledger_path`'s "explicit path override" shape:

    - ``ATHENAEUM_AUTHORITY_MANIFEST`` env — explicit path (highest).
    - ``librarian.authority_manifest_path`` yaml — relative values are
      resolved against ``knowledge_dir``; absolute values pass through.
    - default: ``<knowledge_dir>/authority-manifest.yaml`` — a sibling of
      ``athenaeum.yaml`` at the knowledge root, following the same "config
      lives at the root of the knowledge tree" convention.

    Does not check for existence — callers (:func:`athenaeum.authority.
    load_authority_manifest`) handle a missing file as "no manifest configured"
    (empty, not an error). No seed in ``_DEFAULTS`` (issue athenaeum#231) so this code
    default stays reachable.
    """
    env = os.environ.get("ATHENAEUM_AUTHORITY_MANIFEST")
    if env is not None and env.strip():
        return Path(env).expanduser()

    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("authority_manifest_path")
            if isinstance(raw, str) and raw.strip():
                candidate = Path(raw.strip()).expanduser()
                if not candidate.is_absolute():
                    candidate = knowledge_dir / candidate
                return candidate

    return knowledge_dir / "authority-manifest.yaml"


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
    ``athenaeum run`` does that once (:func:`write_storage_intake_roots`), and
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


def write_storage_intake_roots(
    knowledge_dir: Path, roots: Sequence[tuple[str, str]]
) -> bool:
    """Record *roots* (``(link, target)`` pairs) as ``storage.intake_roots``, once.

    Returns ``False`` and writes nothing when ``athenaeum.yaml`` already has the
    key: the list is recorded one time and is the operator's from then on. An
    empty *roots* is recorded as an empty list, which is what marks the
    installation as recorded.

    The edit is surgical, like :func:`write_owner_config`: the new lines go
    directly under an existing block-style ``storage:`` line (indented like its
    other keys), or a new ``storage:`` block is appended at the end of the file.
    Every other line stays byte-identical. The result is parsed before it is
    written: unless it differs from the old configuration by exactly this key,
    nothing is written and :class:`StorageConfigError` says to add the entries by
    hand (a ``storage:`` section written in flow style, for example).
    """
    text = local.read_config(knowledge_dir) or ""
    before = (yaml.safe_load(text) if text.strip() else None) or {}
    if not isinstance(before, dict):
        raise StorageConfigError(
            "athenaeum.yaml is not a mapping; storage.intake_roots was not recorded"
        )
    storage_before = before.get("storage")
    if isinstance(storage_before, dict) and "intake_roots" in storage_before:
        return False
    wanted = [{"link": link, "target": target} for link, target in roots]
    lines = text.splitlines(keepends=True)
    span = _find_top_level_block(lines, "storage")
    by_hand = (
        "storage.intake_roots could not be recorded in athenaeum.yaml without "
        "rewriting other lines; add it by hand under storage:"
    )
    if span is None:
        if storage_before is not None:
            raise StorageConfigError(by_hand)
        indent = "  "
    else:
        child = next(
            (
                line
                for line in lines[span[0] + 1 : span[1]]
                if line.strip() and not line.lstrip().startswith("#")
            ),
            None,
        )
        indent = "  " if child is None else child[: len(child) - len(child.lstrip())]
        if not indent or indent.strip(" "):
            raise StorageConfigError(by_hand)
    rendered = yaml.safe_dump(
        {"intake_roots": wanted}, sort_keys=False, allow_unicode=True, default_flow_style=False
    )
    block = "".join(indent + line for line in rendered.splitlines(keepends=True))
    if span is None:
        new_text = text
        if new_text and not new_text.endswith("\n"):
            new_text += "\n"
        if new_text and not new_text.endswith("\n\n"):
            new_text += "\n"
        new_text += "storage:\n" + block
    else:
        new_text = "".join(lines[: span[0] + 1]) + block + "".join(lines[span[0] + 1 :])
    expected = dict(before)
    expected["storage"] = {
        "intake_roots": wanted,
        **(storage_before if isinstance(storage_before, dict) else {}),
    }
    try:
        after = yaml.safe_load(new_text)
    except yaml.YAMLError as exc:
        raise StorageConfigError(by_hand) from exc
    if after != expected:
        raise StorageConfigError(by_hand)
    local.write_config(knowledge_dir, new_text)
    return True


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
    ``discard`` phase), with no value and no hash of one. Only a rule discards:
    a field, page type or class that no rule names is ordinary content. **The
    limit:** this governs what the compile run writes. A value already in a raw
    file is not removed by it; that is the write-time screen and the screening
    phase.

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
    ``athenaeum.config.DEFAULT_CONTACT_RULE_FIELDS``. ``athenaeum doctor`` reports a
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
    explicitly opts the class out).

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
                            if isinstance(raw_action, str) and raw_action.strip():
                                action = raw_action.strip().lower()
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
    with a WARNING, mirroring :func:`_env_number`'s malformed-value policy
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


# ---------------------------------------------------------------------------
# Field corrections (issue athenaeum#797, docs/design/field-corrections.md §10.3)
# ---------------------------------------------------------------------------
#
# Every key lives under ``librarian.corrections``. The two structural
# (dict-shaped) keys below — ``fields`` and ``schema_slots`` — follow
# ``resolve_storage_mapping``'s precedent: no ``ATHENAEUM_*`` env override
# (a dict has no single scalar env encoding), EMPTY by default. The scalar
# bound resolvers further down follow ``resolve_delta_max_affected_clusters``'s
# precedent: each resolver's own named env var (see its docstring) wins
# over yaml, which wins over the code default.


def resolve_corrections_fields(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Resolve ``librarian.corrections.fields`` — the attribute allowlist
    that bounds what a correction may write CHEAPLY at tier 0
    (`docs/design/field-corrections.md` §6.3).

    Maps an attribute name to ``{"shape": "scalar"|"list", "writers":
    [...], "monotone": bool}``. **Empty by default** (§10.3) — with no
    config, no attribute is allowlisted, so every correction takes the
    reasoning-tier fallthrough (§8) and nothing is written cheaply. A fresh
    deployment cannot have its wiki written by a mechanical writer until an
    operator opts in per-attribute. Malformed entries (non-string attribute
    name, non-dict definition) are dropped defensively rather than raised —
    a config typo degrades to "this attribute reasons instead of writing
    cheaply," never a crash.
    """
    if not isinstance(config, dict):
        return {}
    librarian_cfg = config.get("librarian") or {}
    if not isinstance(librarian_cfg, dict):
        return {}
    corrections_cfg = librarian_cfg.get("corrections")
    if not isinstance(corrections_cfg, dict):
        return {}
    raw = corrections_cfg.get("fields")
    if not isinstance(raw, dict):
        return {}
    fields: dict[str, dict[str, Any]] = {}
    for name, definition in raw.items():
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(definition, dict):
            continue
        fields[name.strip()] = definition
    return fields


def resolve_corrections_schema_slots(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Resolve ``librarian.corrections.schema_slots`` — the §7.2 schema-
    evolution table (`docs/design/field-corrections.md` §7.2) for attributes that
    ARE on the :func:`resolve_corrections_fields` allowlist but that the
    deployment's schema has no dedicated slot for.

    Maps an attribute name to one of three shapes deciding which §7.2
    disposition an allowlisted-but-slot-less attribute takes:

    - ``{"alias_of": "<other-field>"}`` — a slot exists under a different
      name; the write is transparently redirected there.
    - ``{"propose_amendment": true}`` — no slot, and the deployment wants a
      human-decision schema-amendment proposal (``held-schema-proposal``,
      recorded on `_pending_questions.md`).
    - ``{"prose": true}`` — no slot, one-off; recorded as body prose on the
      entity (``recorded-as-prose``).

    An allowlisted attribute with NO entry here writes directly as ordinary
    frontmatter (schemas.py's per-type models already tolerate unknown keys
    via ``extra="allow"``, the same mechanism source-handle keys use) — §7.2
    only fires when the deployment explicitly asks for non-default routing.
    Empty by default: a deployment opts in per attribute.
    """
    if not isinstance(config, dict):
        return {}
    librarian_cfg = config.get("librarian") or {}
    if not isinstance(librarian_cfg, dict):
        return {}
    corrections_cfg = librarian_cfg.get("corrections")
    if not isinstance(corrections_cfg, dict):
        return {}
    raw = corrections_cfg.get("schema_slots")
    if not isinstance(raw, dict):
        return {}
    slots: dict[str, dict[str, Any]] = {}
    for name, definition in raw.items():
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(definition, dict):
            continue
        slots[name.strip()] = definition
    return slots


def _resolve_corrections_int(
    config: dict[str, Any] | None,
    env_var: str,
    section: str,
    subsection: str,
    yaml_key: str,
    default: int,
) -> int:
    """Shared body for the four §10.2 integer volume bounds below.

    ``section``/``subsection`` are always ``"librarian"``/``"corrections"``
    in practice — passed as explicit literal arguments (not hard-coded in
    this helper's own body) so that
    ``tests/test_config_resolver_parity_generic.py``'s static discovery
    (which walks string-literal call arguments AT EACH RESOLVER'S OWN CALL
    SITE, in source order) sees the full ``env_var`` -> ``librarian`` ->
    ``corrections`` -> ``<key>`` chain from a single call, in the correct
    parent-to-leaf order — a three-level nesting the generic sentinel
    battery cannot otherwise synthesize from a delegated helper's own body.
    """
    value = _env_number(env_var, int)
    if value is not None and value > 0:
        return value
    if isinstance(config, dict):
        section_cfg = config.get(section) or {}
        if isinstance(section_cfg, dict):
            subsection_cfg = section_cfg.get(subsection)
            if isinstance(subsection_cfg, dict):
                raw = subsection_cfg.get(yaml_key)
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return default


def resolve_corrections_max_records_per_batch(config: dict[str, Any] | None) -> int:
    """§10.2 ``librarian.corrections.max_records_per_batch`` (default 5,000).

    Caps how many records :func:`athenaeum.corrections.run_correction_phase`
    reads out of a single correction batch file in one pass; the remainder
    is carried over to a later run rather than processed in the same pass.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_CORRECTIONS_MAX_RECORDS_PER_BATCH",
        "librarian",
        "corrections",
        "max_records_per_batch",
        5000,
    )


def resolve_corrections_max_records_per_run(config: dict[str, Any] | None) -> int:
    """§10.2 ``librarian.corrections.max_records_per_run`` (default 50,000).

    Caps how many correction records :func:`athenaeum.corrections.run_correction_phase`
    applies across ALL batch files in one run; once the cap is hit, every
    remaining batch is left untouched and carried over to the next run.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_CORRECTIONS_MAX_RECORDS_PER_RUN",
        "librarian",
        "corrections",
        "max_records_per_run",
        50000,
    )


def resolve_corrections_retry_days(config: dict[str, Any] | None) -> int:
    """§8.2 ``librarian.corrections.retry_days`` (default 30, issue athenaeum#1988).

    How long a parked ``email-handle-no-match`` correction
    (`athenaeum.corrections.run_correction_phase`'s parked-corrections store)
    is retried before it falls through to the ordinary §8.1 handoff.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_CORRECTIONS_RETRY_DAYS",
        "librarian",
        "corrections",
        "retry_days",
        30,
    )


def resolve_corrections_max_batch_bytes(config: dict[str, Any] | None) -> int:
    """§10.2 ``librarian.corrections.max_batch_bytes`` (default 32 MiB).

    Caps the on-disk size of a single correction batch file
    :func:`athenaeum.corrections.run_correction_phase` will process in one
    pass; an oversize batch is carried over rather than read in full.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_CORRECTIONS_MAX_BATCH_BYTES",
        "librarian",
        "corrections",
        "max_batch_bytes",
        32 * 1024 * 1024,
    )


def resolve_corrections_max_escalations_per_run(config: dict[str, Any] | None) -> int:
    """§10.2 ``librarian.corrections.max_escalations_per_run`` (default 50).

    Caps how many correction conflicts the librarian's escalation phase may
    push onto ``_pending_questions.md`` in a single run, tracked per
    (submitter, field) so the operator sees which target tripped the flood
    guard rather than an undifferentiated count.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_CORRECTIONS_MAX_ESCALATIONS_PER_RUN",
        "librarian",
        "corrections",
        "max_escalations_per_run",
        50,
    )


def resolve_corrections_runtime_share(config: dict[str, Any] | None) -> float:
    """§10.2 ``librarian.corrections.runtime_share`` (default 0.05).

    Mirrors :func:`athenaeum.librarian.librarian_entity_runtime_share`'s
    coercion rules: only ``0 < share < 1`` reserves anything; a bool
    (int-subclass guard), non-numeric, or out-of-range value falls back to
    the default rather than disabling the reserve — unlike the entity
    share, an operator who sets this key at all almost certainly wants SOME
    reserve, so a malformed value should not silently zero it out.
    """
    default = 0.05

    def _coerce(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            share = float(value)
        except (TypeError, ValueError):
            return None
        return share if 0.0 < share < 1.0 else None

    env = os.environ.get("ATHENAEUM_CORRECTIONS_RUNTIME_SHARE")
    if env is not None:
        resolved = _coerce(env)
        if resolved is not None:
            return resolved
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian") or {}
        if isinstance(librarian_cfg, dict):
            corrections_cfg = librarian_cfg.get("corrections")
            if isinstance(corrections_cfg, dict):
                resolved = _coerce(corrections_cfg.get("runtime_share"))
                if resolved is not None:
                    return resolved
    return default


# ---------------------------------------------------------------------------
# Shape-rule engine (issue athenaeum#901, docs/design/field-corrections.md)
# ---------------------------------------------------------------------------
#
# The shape-rule engine compiles recognized foreign record shapes into
# `docs/design/field-corrections.md`-conformant correction batches (`emit`) or
# leaves them for the reasoning tiers (`fallthrough`). It runs in the same
# deterministic phase slot as the field-correction fast path above, and its
# per-run volume bound deliberately MIRRORS `librarian.corrections.
# max_records_per_run` / `runtime_share` (same key names, own
# `librarian.shape_rules` namespace) rather than sharing the corrections
# budget outright — the two phases cost different things (rule matching vs.
# applying an already-compiled batch) and a shared cap would let one starve
# the other silently.


def resolve_shape_rules_max_records_per_run(config: dict[str, Any] | None) -> int:
    """``librarian.shape_rules.max_records_per_run`` (default 50,000).

    Run-level cap on candidate raw files the engine evaluates against rules
    in one run. Mirrors ``librarian.corrections.max_records_per_run``
    (§10.2) — once the cap is hit, remaining candidates are left untouched
    for the next run (never dropped, never partially processed).
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_SHAPE_RULES_MAX_RECORDS_PER_RUN",
        "librarian",
        "shape_rules",
        "max_records_per_run",
        50000,
    )


def resolve_shape_rules_log_no_match(config: dict[str, Any] | None) -> bool:
    """``librarian.shape_rules.log_no_match`` (default False). DEFAULT OFF.

    Issue athenaeum#1274: whether the shape-rules pass writes a per-record
    ``disposition: "no-match"`` row to ``wiki/_shape_rule_dispositions.jsonl``
    for every candidate no rule claimed. On a real deployment those rows were
    99.8% of a 341 MB ledger (1,485,942 of 1,488,689 rows over 9 days) --
    a negative result, regenerated on every nightly pass and re-derivable at
    any time by re-running the phase, sitting inside a git repo whose stated
    value is being small and diffable.

    **Default OFF is safe only because the sole consumer is also off by
    default.** ``no-match`` rows carry ``tier: None``, which is exactly what
    :func:`athenaeum.rule_proposals._grouped_deferred_rows` reads for
    athenaeum#905's shape-frequency detector -- so these rows are NOT inert.
    But that detector is reached only through
    ``librarian._run_rule_proposal_phase``, itself gated on
    :func:`resolve_rule_proposals_enabled` (also default False), which
    returns before any disposition-ledger read when off. With both at their
    defaults, suppressing the write loses nothing.

    **An operator turning on ``librarian.rule_proposals.enabled`` must turn
    this on too**, and must then wait
    :func:`resolve_rule_proposals_window_days` (default 30 days) for the
    detector to accumulate enough history to propose anything -- the ledger
    holds no ``no-match`` history from the period this was off. That coupling
    is deliberately NOT expressed as a derived default: every resolver in
    this module resolves to a literal, and a config value whose default is
    another config value would make "enable detection" quietly mean "wait a
    month" with nothing in config to show for it.

    Mirrors :func:`resolve_rule_proposals_enabled`'s shape: env
    ``ATHENAEUM_SHAPE_RULES_LOG_NO_MATCH`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.shape_rules.log_no_match`` > default
    ``False``. Non-bool yaml values and unrecognized env strings log a warning and fall through to
    the next source.
    """
    env_value = env_bool("ATHENAEUM_SHAPE_RULES_LOG_NO_MATCH", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            sr_cfg = librarian_cfg.get("shape_rules")
            if isinstance(sr_cfg, dict):
                raw = sr_cfg.get("log_no_match")
                if isinstance(raw, bool):
                    return raw
    return False


def resolve_shape_rules_dispositions_retention_days(config: dict[str, Any] | None) -> int:
    """``librarian.shape_rules.dispositions_retention_days`` (default 30).

    How many days of ``wiki/_shape_rule_dispositions.jsonl`` rows
    :func:`athenaeum.rules.prune_shape_rule_dispositions` keeps at the tail of
    every shape-rules phase -- the ledger's retention policy, and what gives
    it a bounded steady state instead of monotonic growth.

    Issue athenaeum#1274 split this out of
    :func:`resolve_rule_proposals_window_days`, which athenaeum#1229 had
    doing double duty. Those are two different questions: ``window_days`` is
    a READ window (how far back the athenaeum#905 detector counts), this is a
    RETENTION policy (how much history the file physically carries). Coupled,
    narrowing the detector's window silently deleted ledger history, and an
    operator who disabled ``librarian.rule_proposals`` outright still had
    retention governed by a key belonging to a phase they had turned off.
    The default matches athenaeum#1229's effective behaviour (``window_days``
    also defaults to 30), so this split is a no-op for existing deployments.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_SHAPE_RULES_DISPOSITIONS_RETENTION_DAYS",
        "librarian",
        "shape_rules",
        "dispositions_retention_days",
        30,
    )


def resolve_shape_rules_runtime_share(config: dict[str, Any] | None) -> float:
    """``librarian.shape_rules.runtime_share`` (default 0.05).

    Fraction of ``librarian.max_runtime`` the shape-rule phase may spend,
    mirroring :func:`resolve_corrections_runtime_share`'s mechanism exactly
    (own env var, own yaml key, same coercion rules: only ``0 < share < 1``
    reserves anything).
    """
    default = 0.05

    def _coerce(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            share = float(value)
        except (TypeError, ValueError):
            return None
        return share if 0.0 < share < 1.0 else None

    env = os.environ.get("ATHENAEUM_SHAPE_RULES_RUNTIME_SHARE")
    if env is not None:
        resolved = _coerce(env)
        if resolved is not None:
            return resolved
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian") or {}
        if isinstance(librarian_cfg, dict):
            shape_rules_cfg = librarian_cfg.get("shape_rules")
            if isinstance(shape_rules_cfg, dict):
                resolved = _coerce(shape_rules_cfg.get("runtime_share"))
                if resolved is not None:
                    return resolved
    return default


def resolve_rule_proposals_threshold(config: dict[str, Any] | None) -> int:
    """``librarian.rule_proposals.threshold`` (default 50).

    Issue athenaeum#905 AC1/AC2, respecified by issue athenaeum#1229 part 2: the
    count of DISTINCT RECORDS (by ``source_ref``, never disposition ROWS --
    see :func:`athenaeum.rule_proposals._distinct_record_count`, the single
    function that makes this concrete) -- grouped by ``(source,
    key_fingerprint)``, restricted to rows the shape-rules pass deferred to
    the reasoning ladder (``tier is None`` in
    ``_shape_rule_dispositions.jsonl``; see :mod:`athenaeum.rule_proposals`)
    -- that must be crossed within :func:`resolve_rule_proposals_window_days`
    before the librarian drafts a candidate rule for that shape.

    Counting rows instead of records is a real, ~9.5x-consequential
    difference in practice: before the ledger deduped re-evaluations at
    write time (issue athenaeum#1229 part 1), a handful of records
    re-evaluated on every nightly run alone crossed a threshold of 50 by
    row count while their DISTINCT record count stayed far below it (57 of
    66 shapes crossed by row count vs. 6 by distinct record on the
    deployment that motivated athenaeum#1229). This docstring's "record count"
    was always the intent; :mod:`athenaeum.rule_proposals` now measures it,
    not rows.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_RULE_PROPOSALS_THRESHOLD",
        "librarian",
        "rule_proposals",
        "threshold",
        50,
    )


def resolve_rule_proposals_window_days(config: dict[str, Any] | None) -> int:
    """``librarian.rule_proposals.window_days`` (default 30).

    Issue athenaeum#905's "configurable window": the detector only counts
    ``_shape_rule_dispositions.jsonl`` rows whose ``at`` timestamp falls
    within this many days of "now".
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_RULE_PROPOSALS_WINDOW_DAYS",
        "librarian",
        "rule_proposals",
        "window_days",
        30,
    )


def resolve_rule_proposals_exemplar_count(config: dict[str, Any] | None) -> int:
    """``librarian.rule_proposals.exemplar_count`` (default 5).

    Issue athenaeum#905 AC2's "K exemplars" -- how many readable raw records
    of a detected shape are embedded in the one drafting call.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_RULE_PROPOSALS_EXEMPLAR_COUNT",
        "librarian",
        "rule_proposals",
        "exemplar_count",
        5,
    )


def resolve_rule_proposals_enabled(config: dict[str, Any] | None) -> bool:
    """``librarian.rule_proposals.enabled`` (default False). DEFAULT OFF.

    Issue athenaeum#1063: gates the wiring of
    :func:`athenaeum.rule_proposals.run_rule_proposal_detection` into the
    nightly ``athenaeum run`` loop (``librarian._run_rule_proposal_phase``).
    With this off (the default), the phase returns immediately -- zero LLM
    calls, no client constructed, no disposition-ledger read.

    Mirrors :func:`resolve_verdict_ledger_enabled`'s shape: env
    ``ATHENAEUM_RULE_PROPOSALS_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.rule_proposals.enabled`` > default
    ``False``. Default OFF is deliberate: this wiring adds a NEW unattended
    language-model call to the nightly run -- real recurring spend an
    operator must opt into rather than discover behind a detector issue (see
    athenaeum#1063's own text). Set ``librarian.rule_proposals.enabled: true``
    (or the env var) to turn it on. Non-bool yaml values and unrecognized env strings log a warning
    and fall through to the next source.
    """
    env_value = env_bool("ATHENAEUM_RULE_PROPOSALS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        librarian_cfg = config.get("librarian")
        if isinstance(librarian_cfg, dict):
            rp_cfg = librarian_cfg.get("rule_proposals")
            if isinstance(rp_cfg, dict):
                raw = rp_cfg.get("enabled")
                if isinstance(raw, bool):
                    return raw
    return False


def resolve_verdict_ledger_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the verdict-ledger opt-in (issue athenaeum#712). DEFAULT OFF.

    Gates the ENTIRE verdict-ledger subsystem (:mod:`athenaeum.verdicts`):
    with this off, ``athenaeum run`` never touches ``wiki/_verdicts/`` (no
    new file, no new run-summary phase, no exit-code change — byte-identical
    to before athenaeum#712), and a merge approve/reject via ``athenaeum
    ingest-answers`` never writes a verdict entry. Mirrors
    :func:`resolve_reasoning_tier_auditing_enabled`'s shape exactly: env
    ``ATHENAEUM_VERDICT_LEDGER_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.verdict_ledger_enabled`` > default
    ``False``. No seed in ``_DEFAULTS`` (issue athenaeum#231). Default OFF is
    deliberate — the comparator that would populate the ledger with real
    verdicts does not exist yet (a separate, future child of athenaeum#709);
    turning this on before then only exercises the store/schema/epoch
    machinery via the merge approve/reject decisions the pipeline already
    makes. Non-bool yaml values and unrecognized env strings log a warning and fall through to the
    next source.
    """
    env_value = env_bool("ATHENAEUM_VERDICT_LEDGER_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("verdict_ledger_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_transcript_receipts_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the transcript-receipt ledger opt-in (issue athenaeum#753). DEFAULT OFF.

    Gates the ENTIRE durable-transcript-receipt subsystem
    (:mod:`athenaeum.transcript_receipts`): with this off, nightly intake
    never touches ``wiki/_transcript_receipts/`` (no new file, no new
    run-summary line) and the athenaeum#752 ``correct_*`` authorship gate
    (``resolutions._transcript_authorizes_correct``) makes the EXACT same
    decision it always did — byte-identical to before this issue existed,
    pinned by ``tests/test_transcript_receipts.py::TestGateFlagOffByteIdentical``.
    With it on, intake writes one no-plaintext receipt per memory with a
    resolvable origin and a present transcript, and the gate additionally
    authorizes a rolled-off memory against a matching ``"user-stated"``
    receipt and refuses when a receipt's recorded transcript prefix no
    longer matches the live file (tamper detection).

    Mirrors :func:`resolve_verdict_ledger_enabled`'s shape exactly: env
    ``ATHENAEUM_TRANSCRIPT_RECEIPTS_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.transcript_receipts_enabled`` >
    default ``False``. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    Non-bool yaml values and unrecognized env strings log a warning and fall through to the next
    source.
    """
    env_value = env_bool("ATHENAEUM_TRANSCRIPT_RECEIPTS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("transcript_receipts_enabled")
            if isinstance(raw, bool):
                return raw
    return False


class ReceiptSealerConfigError(ValueError):
    """An unknown transcript-receipt sealer or key-provider value (issue athenaeum#2039).

    Raised rather than falling back to not sealing: a typo in a security
    knob that silently disabled signing would be invisible in the ledger,
    which is the one failure mode an operator could not detect after the
    fact. Mirrors :class:`SensitivityRoutingConfigError`'s shape.
    """


#: Accepted ``librarian.receipt_sealer`` values (issue athenaeum#2039).
RECEIPT_SEALERS = ("noop", "signing")

#: Accepted key-provider values behind the signing sealer. One adapter today;
#: a hardware key or KMS is a later ENTRY here plus its own provider class,
#: never a variant of the 1Password one (operator ruling 2026-10-25).
RECEIPT_SIGNING_KEY_PROVIDERS = ("onepassword",)

#: There is NO default private-key reference (issue athenaeum#2205,
#: operator ruling 2026-10-30: no specific vault or item may be named in a
#: shipped default). Receipt signing is opt-in and now requires an
#: explicit ``librarian.receipt_signing.op_reference``; with none set,
#: :class:`athenaeum.receipt_sealers.OnePasswordServiceAccountKeyProvider`
#: raises :class:`athenaeum.receipt_sealers.KeyUnavailable`, which is the
#: SAME degradation path as a missing credential — intake appends unsealed
#: lines and logs one warning. It is deliberately not a hard config error:
#: a nightly run must not start failing because signing was switched on
#: before the reference was set.
#:
#: What the reference should point at, for an operator writing one: a
#: 1Password **SSH Key** item (Ed25519), bare ``private key`` field —
#: ``op://<vault>/<item>/private key``. ``op read`` on that field returns
#: **PKCS8 PEM**, a plain ``PRIVATE KEY`` PEM block, not OpenSSH, and
#: specifically the RFC 5958 *v2* ``OneAsymmetricKey`` encoding, private
#: key plus the optional public key, which is what 1Password emits for
#: Ed25519 (issue athenaeum#2142 corrected an earlier comment here that
#: claimed OpenSSH). Appending ``?ssh-format=openssh`` yields an
#: ``OPENSSH PRIVATE KEY`` block instead. The query is OPTIONAL: all three
#: encodings load (see
#: :func:`athenaeum.receipt_sealers._load_private_key`), so a reference
#: needs no vendor query syntax.
DEFAULT_RECEIPT_SIGNING_OP_REFERENCE = ""

#: No default public-key reference either (issue athenaeum#2205). Normally
#: the public reference is DERIVED from whatever private reference is
#: configured (see :func:`resolve_receipt_signing_public_key_ref`); this
#: constant is only reached when the private reference is unset or has no
#: field segment to replace, and an empty string there means "derive the
#: public half from the private key", not "read this other item".
DEFAULT_RECEIPT_SIGNING_PUBLIC_KEY_REF = ""


def resolve_receipt_sealer(config: dict[str, Any] | None) -> str:
    """Resolve which receipt sealer to use (issue athenaeum#2039). DEFAULT ``"noop"``.

    ``librarian.receipt_sealer`` selects the
    :class:`athenaeum.transcript_receipts.Sealer`
    :func:`athenaeum.receipt_sealers.select_sealer` builds: ``noop`` (the
    default — git history of the knowledge repo is the only tamper evidence,
    which is a log and not a seal) or ``signing`` (Ed25519 signatures over
    each appended receipt range, with the key held outside the nightly
    process).

    Turning this on does NOT make the nightly need the key: with ``signing``
    set and no credential reachable, intake appends UNSEALED lines and logs
    exactly one warning. Sealing is then ``athenaeum receipts seal``, a
    supervised step.

    yaml only, no env override — this is a durable property of a knowledge
    repo, not a per-invocation one. Any value outside ``noop``/``signing``
    raises :class:`ReceiptSealerConfigError`; it never falls back to off.
    """
    if isinstance(config, dict):
        librarian = config.get("librarian")
        if isinstance(librarian, dict):
            raw = librarian.get("receipt_sealer")
            if raw is not None:
                if not isinstance(raw, str) or raw not in RECEIPT_SEALERS:
                    raise ReceiptSealerConfigError(
                        f"librarian.receipt_sealer: unknown sealer {raw!r}; "
                        f"expected one of {list(RECEIPT_SEALERS)}"
                    )
                return raw
    return "noop"


def resolve_receipt_signing_key_provider(config: dict[str, Any] | None) -> str:
    """Resolve where the receipt signing key lives (issue athenaeum#2039).

    ``librarian.receipt_signing.key_provider`` names the adapter behind
    :class:`athenaeum.receipt_sealers.SigningKeyProvider`. One adapter today,
    ``onepassword`` (a 1Password service account reading an ``op://``
    reference through the ``op`` CLI), which is therefore also the default.

    Key placement is an adapter seam by operator ruling: a hardware key or a
    KMS becomes a NEW value here with its own provider class, never a branch
    inside the 1Password one. An unknown value raises
    :class:`ReceiptSealerConfigError`.
    """
    raw: Any = None
    # The three key segments are read INLINE, in order, rather than
    # through a shared helper: `tests/test_config_resolver_parity_generic.py`
    # discovers a resolver's yaml path from the string literals in its own
    # body (following only `_resolve*`-named helpers), so a factored-out
    # lookup hides `librarian`/`receipt_signing` from that gate and the
    # key reads as dead.
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _signing = _librarian.get("receipt_signing")
            if isinstance(_signing, dict):
                raw = _signing.get("key_provider")
    if raw is not None:
        if not isinstance(raw, str) or raw not in RECEIPT_SIGNING_KEY_PROVIDERS:
            raise ReceiptSealerConfigError(
                f"librarian.receipt_signing.key_provider: unknown provider {raw!r}; "
                f"expected one of {list(RECEIPT_SIGNING_KEY_PROVIDERS)}"
            )
        return raw
    return "onepassword"


def resolve_receipt_signing_op_reference(config: dict[str, Any] | None) -> str:
    """Resolve the private-key ``op://`` reference (issue athenaeum#2039).

    ``librarian.receipt_signing.op_reference`` is read with ``op read`` by the
    1Password provider, inside the signing call only — the key is never
    written to disk or cached.

    **There is NO default** (issue athenaeum#2205): unset, this returns the
    empty string and signing is unavailable rather than pointed at some
    operator's vault. Point it at an Ed25519 **SSH Key** item's bare
    ``private key`` field — ``op://<vault>/<item>/private key``.

    **What ``op read`` actually returns for that field is PKCS8 PEM** — a
    plain ``PRIVATE KEY`` PEM block, not OpenSSH: 1Password serves the
    RFC 5958 *v2* ``OneAsymmetricKey`` encoding for an Ed25519 SSH Key item,
    168 bytes over four lines. Appending ``?ssh-format=openssh`` to the
    reference yields an ``OPENSSH PRIVATE KEY`` block instead.

    **The query is optional.** All three encodings are accepted — OpenSSH, v1
    PKCS8 PEM, and the v2 form the bare field serves — so a reference needs
    the query only when something else downstream wants the OpenSSH shape,
    and rotating to a plain PEM item needs no code or config change.
    """
    raw: Any = None
    # The three key segments are read INLINE, in order, rather than
    # through a shared helper: `tests/test_config_resolver_parity_generic.py`
    # discovers a resolver's yaml path from the string literals in its own
    # body (following only `_resolve*`-named helpers), so a factored-out
    # lookup hides `librarian`/`receipt_signing` from that gate and the
    # key reads as dead.
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _signing = _librarian.get("receipt_signing")
            if isinstance(_signing, dict):
                raw = _signing.get("op_reference")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return DEFAULT_RECEIPT_SIGNING_OP_REFERENCE


def resolve_receipt_signing_public_key_ref(config: dict[str, Any] | None) -> str:
    """Resolve the public-key ``op://`` reference (issue athenaeum#2039).

    ``librarian.receipt_signing.public_key_ref`` lets verification read only
    the PUBLIC half, which is all ``athenaeum receipts verify`` needs — so a
    machine that may verify need not be a machine that may sign. Prefer the
    inline form (see :func:`resolve_receipt_signing_public_key_openssh`) when
    verification should run with no 1Password access at all.

    **Unset, it is DERIVED from the private-key reference** — the same vault
    and item, field ``public key`` — never a fixed constant (Seer review on
    PR athenaeum#2137). A constant default would pair a custom private-key
    reference with the stock item's public key, so signing and verification
    would use different keys and every seal would fail for a reason the
    output could not explain. Derivation keeps the pair coherent by
    construction; an item whose public field is named something else needs
    this key set explicitly. With no private reference configured either
    (the default since issue athenaeum#2205) this is the empty string,
    which the provider reads as "derive from the private key" — and there
    being no private key to read is what makes signing unavailable.
    """
    raw: Any = None
    # The three key segments are read INLINE, in order, rather than
    # through a shared helper: `tests/test_config_resolver_parity_generic.py`
    # discovers a resolver's yaml path from the string literals in its own
    # body (following only `_resolve*`-named helpers), so a factored-out
    # lookup hides `librarian`/`receipt_signing` from that gate and the
    # key reads as dead.
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _signing = _librarian.get("receipt_signing")
            if isinstance(_signing, dict):
                raw = _signing.get("public_key_ref")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    private_ref = resolve_receipt_signing_op_reference(config)
    head, sep, _field = private_ref.rpartition("/")
    if sep and head:
        return f"{head}/public key"
    return DEFAULT_RECEIPT_SIGNING_PUBLIC_KEY_REF


def resolve_receipt_signing_public_key_openssh(config: dict[str, Any] | None) -> str | None:
    """Resolve an inline public key for verification (issue athenaeum#2039). DEFAULT none.

    ``librarian.receipt_signing.public_key_openssh`` holds an
    ``ssh-ed25519 AAAA...`` line verbatim. A public key is not a secret, and
    committing it to the knowledge repo is what lets ``athenaeum receipts
    verify`` run unattended, anywhere, with no credential and no ``op``
    binary. When set it takes precedence over the ``op://`` public-key
    reference.
    """
    raw: Any = None
    # The three key segments are read INLINE, in order, rather than
    # through a shared helper: `tests/test_config_resolver_parity_generic.py`
    # discovers a resolver's yaml path from the string literals in its own
    # body (following only `_resolve*`-named helpers), so a factored-out
    # lookup hides `librarian`/`receipt_signing` from that gate and the
    # key reads as dead.
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _signing = _librarian.get("receipt_signing")
            if isinstance(_signing, dict):
                raw = _signing.get("public_key_openssh")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def resolve_writer_registry_path(
    knowledge_dir: Path,
    config: dict[str, Any] | None = None,
) -> Path:
    """Resolve the writer registry path (issue athenaeum#2041).

    The writer registry (:func:`athenaeum.access.load_writer_registry`) LABELS named
    writers; it does not verify them and never confers authority. Mirrors
    :func:`resolve_authority_manifest_path`:

    - ``ATHENAEUM_WRITER_REGISTRY`` env -- explicit path (highest).
    - ``librarian.writer_registry_path`` yaml -- relative values resolve
      against ``knowledge_dir``; absolute values pass through.
    - default: ``<knowledge_dir>/writer-registry.yaml``.

    Does not check for existence: a missing file is an empty registry. No
    seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    env = os.environ.get("ATHENAEUM_WRITER_REGISTRY")
    if env is not None and env.strip():
        return Path(env).expanduser()

    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("writer_registry_path")
            if isinstance(raw, str) and raw.strip():
                candidate = Path(raw.strip()).expanduser()
                if not candidate.is_absolute():
                    candidate = knowledge_dir / candidate
                return candidate

    return knowledge_dir / "writer-registry.yaml"


def resolve_principals_path(
    knowledge_dir: Path,
    config: dict[str, Any] | None = None,
) -> Path:
    """Resolve the principals registry path (issue athenaeum#3286).

    ``principals.yaml`` names the people, services and installations an install
    knows (:mod:`athenaeum.access.principals`). It labels and links; it never
    confers a right. Precedence, highest first:

    - ``ATHENAEUM_PRINCIPALS`` env -- explicit path.
    - ``access.principals`` yaml -- relative values resolve against
      ``knowledge_dir``; absolute values pass through.
    - the legacy writer-registry location (``ATHENAEUM_WRITER_REGISTRY`` env, or
      ``librarian.writer_registry_path`` yaml), when set: the old key is read as a
      fallback, and the loader upgrades a version-1 file in memory.
    - default: ``<knowledge_dir>/principals.yaml``, or the legacy
      ``<knowledge_dir>/writer-registry.yaml`` when only that file exists.

    Does not check the explicit forms for existence: a missing file is an empty
    registry. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    env = os.environ.get("ATHENAEUM_PRINCIPALS")
    if env is not None and env.strip():
        return Path(env).expanduser()

    if isinstance(config, dict):
        section = config.get("access")
        if isinstance(section, dict):
            raw = section.get("principals")
            if isinstance(raw, str) and raw.strip():
                candidate = Path(raw.strip()).expanduser()
                if not candidate.is_absolute():
                    candidate = knowledge_dir / candidate
                return candidate

    legacy_env = os.environ.get("ATHENAEUM_WRITER_REGISTRY")
    legacy_configured = (
        isinstance(config, dict)
        and isinstance(config.get("librarian"), dict)
        and isinstance(config["librarian"].get("writer_registry_path"), str)
        and bool(config["librarian"]["writer_registry_path"].strip())
    )
    if (legacy_env is not None and legacy_env.strip()) or legacy_configured:
        return resolve_writer_registry_path(knowledge_dir, config)

    default = knowledge_dir / "principals.yaml"
    legacy_default = knowledge_dir / "writer-registry.yaml"
    if not local.probe(default).exists and local.probe(legacy_default).exists:
        return legacy_default
    return default


def resolve_signal_mining_threshold(config: dict[str, Any] | None) -> int:
    """``librarian.signal_mining.threshold`` (default 5).

    Issue athenaeum#719 AC1: the self-tuning loop's shape-mining pass groups
    the verdict ledger's ``underdetermined`` entries by typed shape (missing
    dimensions + memory class + scope pattern — see
    :mod:`athenaeum.signal_mining`). A shape recurring across at least this
    many DISTINCT pairs within :func:`resolve_signal_mining_window_days` is
    the trigger for a dimension proposal. Deliberately a small default: the
    loop's own convergence-reporting AC requires this to be low enough that
    real recurrence is visible quickly, not tuned only after a huge backlog
    accumulates.
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_SIGNAL_MINING_THRESHOLD",
        "librarian",
        "signal_mining",
        "threshold",
        5,
    )


def resolve_signal_mining_window_days(config: dict[str, Any] | None) -> int:
    """``librarian.signal_mining.window_days`` (default 30).

    Issue athenaeum#719 AC1's "configurable window": the shape-mining pass
    only counts verdict-ledger entries whose ``at`` timestamp falls within
    this many days of "now".
    """
    return _resolve_corrections_int(
        config,
        "ATHENAEUM_SIGNAL_MINING_WINDOW_DAYS",
        "librarian",
        "signal_mining",
        "window_days",
        30,
    )


def resolve_signal_mining_enabled(config: dict[str, Any] | None) -> bool:
    """``librarian.signal_mining.enabled`` (default False). DEFAULT OFF.

    Issue athenaeum#719's self-tuning loop (mining -> dimension proposals ->
    ratification -> convergence reporting): with this off, the nightly
    librarian's mining phase is not invoked at all and nothing about an
    existing deployment's behavior changes. Mirrors
    :func:`resolve_verdict_ledger_enabled`'s shape exactly: env
    ``ATHENAEUM_SIGNAL_MINING_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.signal_mining.enabled`` > default
    ``False``. An operator enables this deliberately, after seeing what the
    loop would have proposed via :func:`resolve_signal_mining_dry_run`.
    """
    env_value = env_bool("ATHENAEUM_SIGNAL_MINING_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            section_cfg = cfg.get("signal_mining")
            if isinstance(section_cfg, dict):
                raw = section_cfg.get("enabled")
                if isinstance(raw, bool):
                    return raw
    return False


def resolve_signal_mining_dry_run(config: dict[str, Any] | None) -> bool:
    """``librarian.signal_mining.dry_run`` (default True).

    Issue athenaeum#719's wiring AC: "Provide a dry-run mode that lists
    proposals without queueing them." Consulted only when
    :func:`resolve_signal_mining_enabled` is True. Defaulting to True means
    the first time an operator flips the master switch on, the loop lists
    what it would have proposed rather than immediately queueing anything —
    the operator must take a second, explicit step
    (``librarian.signal_mining.dry_run: false``) to let proposals reach the
    queue. Mirrors :func:`resolve_signal_mining_enabled`'s env/yaml/default
    precedence.
    """
    env_value = env_bool("ATHENAEUM_SIGNAL_MINING_DRY_RUN", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            section_cfg = cfg.get("signal_mining")
            if isinstance(section_cfg, dict):
                raw = section_cfg.get("dry_run")
                if isinstance(raw, bool):
                    return raw
    return True


def resolve_dimension_proposals_enabled(config: dict[str, Any] | None) -> bool:
    """``librarian.dimension_proposals.enabled`` (default False). DEFAULT OFF.

    Issue athenaeum#2015 (athenaeum#719 Plan step 3), wired by athenaeum#3647:
    with this off the signal-mining phase drafts no dimension proposal and
    writes nothing to ``_dimension_proposals.jsonl``. Needs
    ``librarian.signal_mining.enabled`` on as well (signal mining stays the
    master switch). Mirrors :func:`resolve_signal_mining_enabled`'s shape exactly:
    env ``ATHENAEUM_DIMENSION_PROPOSALS_ENABLED``
    (``1``/``true``/``yes``/``on``, case-insensitive) > yaml
    ``librarian.dimension_proposals.enabled`` > default ``False``.
    """
    env_value = env_bool("ATHENAEUM_DIMENSION_PROPOSALS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            section_cfg = cfg.get("dimension_proposals")
            if isinstance(section_cfg, dict):
                raw = section_cfg.get("enabled")
                if isinstance(raw, bool):
                    return raw
    return False


def resolve_dimension_proposals_dry_run(config: dict[str, Any] | None) -> bool:
    """``librarian.dimension_proposals.dry_run`` (default True).

    Issue athenaeum#2015's dry-run-listing AC (athenaeum#719 Plan step 2's
    remaining half): drafted proposals are computed and reported but never
    appended to ``_dimension_proposals.jsonl`` while this is true; OR'd with the
    run's own dry run and ``librarian.signal_mining.dry_run`` (athenaeum#3647).
    Consulted only when :func:`resolve_dimension_proposals_enabled` is True. Mirrors
    :func:`resolve_signal_mining_dry_run`'s env/yaml/default precedence.
    """
    env_value = env_bool("ATHENAEUM_DIMENSION_PROPOSALS_DRY_RUN", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            section_cfg = cfg.get("dimension_proposals")
            if isinstance(section_cfg, dict):
                raw = section_cfg.get("dry_run")
                if isinstance(raw, bool):
                    return raw
    return True


def resolve_auto_apply_proposals_enabled(config: dict[str, Any] | None) -> bool:
    """``librarian.auto_apply_proposals.enabled`` (default False). DEFAULT OFF.

    Issue athenaeum#3647: the switch for the auto-apply-threshold drafter and
    the attribution-threshold drafter that the nightly
    ``auto_apply_proposals`` phase runs. Needs ``librarian.signal_mining.enabled``
    on as well (signal mining stays the master switch); with either off, neither
    drafter runs and no ledger is written. Env
    ``ATHENAEUM_AUTO_APPLY_PROPOSALS_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.auto_apply_proposals.enabled`` >
    default ``False``.
    """
    env_value = env_bool("ATHENAEUM_AUTO_APPLY_PROPOSALS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            section_cfg = cfg.get("auto_apply_proposals")
            if isinstance(section_cfg, dict):
                raw = section_cfg.get("enabled")
                if isinstance(raw, bool):
                    return raw
    return False


def resolve_rejected_merge_cooldown_days(config: dict[str, Any] | None) -> int:
    """Resolve how long a HUMAN merge rejection suppresses re-proposal (issue athenaeum#2077).

    The merge proposers (:func:`athenaeum.name_structure.propose_qualified_name_merges`
    and :func:`athenaeum.wiki_dedupe.propose_wiki_page_merges`) skip any
    source set a human rejected in ``_pending_merges.md`` /
    ``_pending_merges_archive.md``.
    ``librarian.rejected_merge_cooldown_days`` is the decay: after this many
    days since the rejection the pair may be proposed again (the new
    proposal's rationale names the earlier rejection). ``0`` (the default)
    means a rejection never expires. An approved-then-folded source set is
    never re-proposed regardless of this value.

    Precedence: yaml ``librarian.rejected_merge_cooldown_days`` (a
    non-negative ``int``) > default ``0``. Negative, non-integer and
    boolean values fall through to the default. No seed in ``_DEFAULTS``
    (issue athenaeum#231).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("rejected_merge_cooldown_days")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                return raw
    return 0


def resolve_name_collision_automerge_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the name-collision auto-merge opt-in (issue athenaeum#1170). DEFAULT OFF.

    Gates only the UNAMBIGUOUS-collision auto-merge branch of
    :func:`athenaeum.name_collisions.resolve_name_collisions` — with this
    off (the default), every collision the nightly scan finds still writes
    a proposal block to ``_pending_merges.md``, it just never self-approves.

    This default is a deliberate, reasoned choice, not an oversight: issue
    athenaeum#1170 was split on 2026-08-31 from the one-time destructive
    repair sweep over collisions ALREADY PRESENT in the operator's live
    corpus, which is issue athenaeum#1246 — ``~operator``-gated and blocked
    by this issue. Shipping auto-merge ON by default here would make the
    very next nightly run perform exactly that unattended sweep, defeating
    the split athenaeum#1170 -> athenaeum#1246 was meant to create. So the
    auto-merge path is fully built and fully tested (see
    :mod:`athenaeum.name_collisions` and its test suite) and ships OFF: an
    operator who explicitly sets ``librarian.name_collision_automerge:
    true`` gets auto-merge of the unambiguous subset only (an ambiguous
    collision always queues for human review regardless of this flag), and
    every auto-merge is reversible via ``git revert``/``git show`` by
    construction (the same ``fold-into-existing`` write path issue athenaeum#947
    already made recoverable).

    Precedence: yaml ``librarian.name_collision_automerge`` (a plain
    ``bool``) overrides the ``False`` default; anything else (missing,
    non-bool) falls through to ``False``.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("name_collision_automerge")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_audit_on_touch_freshness_hours(config: dict[str, Any] | None) -> float:
    """Resolve the audit-on-touch freshness window in hours (issue athenaeum#1627).

    A page whose ``last_audited`` falls inside this window of "now" is
    skipped by :func:`athenaeum.audit_on_touch.audit_on_touch` (counted
    ``audit_on_touch.skipped_fresh``) rather than re-audited before the
    librarian touches it again — the plan's "a page touched repeatedly in
    one run is audited once" rule, generalized to any window an operator
    configures, not just a single run.

    Precedence: ``ATHENAEUM_AUDIT_ON_TOUCH_FRESHNESS_HOURS`` env > yaml
    ``librarian.audit_on_touch_freshness_hours`` > the issue's suggested
    default, ``24.0``. A non-positive value (env or yaml) falls through to
    the default — mirrors :func:`_resolve_positive_int_knob`'s "cannot
    silently disable the guardrail" reasoning: a zero/negative window would
    make every touch re-audit, defeating the freshness gate this knob
    configures. No seed in ``_DEFAULTS`` (issue athenaeum#231). This default
    (``24.0``) intentionally mirrors :data:`athenaeum.audit_on_touch.
    DEFAULT_FRESHNESS_HOURS` — kept as a separate literal rather than an
    import since this module (L2) may not import that one (L4, issue
    athenaeum#1280 layering).
    """
    default = 24.0

    value = _env_number("ATHENAEUM_AUDIT_ON_TOUCH_FRESHNESS_HOURS", float)
    if value is not None and value > 0:
        return value

    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("audit_on_touch_freshness_hours")
            if raw is not None and not isinstance(raw, bool):
                try:
                    yaml_value = float(raw)
                except (TypeError, ValueError):
                    return default
                if yaml_value > 0:
                    return yaml_value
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


# ---------------------------------------------------------------------------
# Five-verdict comparator, phase 2 (issue athenaeum#715) -- auto-supersession,
# its rate limits, and the two instruments. Every knob here is inert unless
# the comparator subsystem is the only caller. See ``docs/reference/configuration.md``.
# ---------------------------------------------------------------------------


def resolve_auto_supersession_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the auto-supersession opt-in (issue athenaeum#715). DEFAULT OFF.

    Auto-supersession RETIRES a claim -- the one genuinely destructive effect
    in the comparator's verdict set -- so it ships behind its own switch
    *inside* the always-on comparator rather than riding on it. An operator who wants the
    comparator's verdicts without any automatic retirement turns this off and every contradiction
    routes to the decision queue instead.

    Env ``ATHENAEUM_AUTO_SUPERSESSION_ENABLED``
    (``1``/``true``/``yes``/``on``, case-insensitive) > yaml
    ``librarian.auto_supersession_enabled`` > default ``False``. No seed in
    ``_DEFAULTS`` (issue athenaeum#231).
    """
    env_value = env_bool("ATHENAEUM_AUTO_SUPERSESSION_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("auto_supersession_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_standing_state_claim_kinds(config: dict[str, Any] | None) -> frozenset[str]:
    """Resolve which :data:`athenaeum.models.CLAIM_KINDS` count as STANDING STATE.

    Issue athenaeum#715's first auto-supersession precondition is "it is a
    standing-state fact" -- a claim about a state that holds until something
    changes it, so that a later claim about the same coordinates genuinely
    REPLACES it. The default set is ``fact``, ``decision``, ``policy``.

    The three excluded kinds are excluded on purpose, and an operator
    widening this set should know why:

    - ``observation`` is a point-in-time event. A later observation does not
      retire an earlier one; both happened.
    - ``opinion`` is evaluative -- two asserters may hold different, both-valid
      opinions. athenaeum#327 already routes an opinion pair to ``attribute_both``
      rather than a precedence winner; auto-retiring one would contradict that.
    - ``definition`` is timeless.

    An UNCLASSIFIED claim (``claim_kind`` absent -- the fail-open ``""`` of
    :func:`athenaeum.models.parse_claim_kind`) is never standing-state here.
    That is deliberate fail-CLOSED behaviour for a destructive action: the
    rest of the codebase fails open on an unclassified claim because the
    consequence is only a missed optimisation, whereas here the consequence
    is retiring a claim nobody classified.

    Env ``ATHENAEUM_STANDING_STATE_CLAIM_KINDS`` (comma-separated) > yaml
    ``librarian.standing_state_claim_kinds`` (a list) > the default set.
    Values outside :data:`athenaeum.models.CLAIM_KINDS` are dropped; an empty
    result falls through to the default rather than disabling every
    precondition silently.
    """
    from athenaeum.models import CLAIM_KINDS

    default = frozenset({"fact", "decision", "policy"})
    raw_values: list[str] = []
    env = os.environ.get("ATHENAEUM_STANDING_STATE_CLAIM_KINDS")
    if env is not None:
        raw_values = [part.strip() for part in env.split(",")]
    elif isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("standing_state_claim_kinds")
            if isinstance(raw, (list, tuple)):
                raw_values = [str(part).strip() for part in raw if isinstance(part, str)]
    resolved = frozenset(value for value in raw_values if value in CLAIM_KINDS)
    return resolved or default


def resolve_supersession_self_revision_window_days(config: dict[str, Any] | None) -> int:
    """Resolve the PER-CLAIM self-revision rate-limit window, in days (athenaeum#715).

    "The third auto-supersession of the same claim by the same asserter
    within 90 days queue-flags instead of auto-applying" -- this is the 90.
    Per-claim limits catch OSCILLATION (one asserter flip-flopping a single
    fact); the per-asserter limit
    (:func:`resolve_supersession_asserter_weekly_max`) catches diffuse drift.

    Env ``ATHENAEUM_SUPERSESSION_SELF_REVISION_WINDOW_DAYS`` > yaml
    ``librarian.supersession_self_revision_window_days`` > ``90``. See
    :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config,
        "supersession_self_revision_window_days",
        "ATHENAEUM_SUPERSESSION_SELF_REVISION_WINDOW_DAYS",
        90,
    )


def resolve_supersession_claim_window_max(config: dict[str, Any] | None) -> int:
    """Resolve the PER-CLAIM self-revision cap inside the window (athenaeum#715).

    The ORDINAL of the auto-supersession that must queue-flag rather than
    auto-apply: at the default ``3``, the first two same-asserter
    self-revisions of one claim inside
    :func:`resolve_supersession_self_revision_window_days` auto-apply and the
    third does not. Counting is over the audit trail
    (:mod:`athenaeum.supersession`'s ledger), not over frontmatter.

    Env ``ATHENAEUM_SUPERSESSION_CLAIM_WINDOW_MAX`` > yaml
    ``librarian.supersession_claim_window_max`` > ``3``.
    """
    return _resolve_positive_int_knob(
        config,
        "supersession_claim_window_max",
        "ATHENAEUM_SUPERSESSION_CLAIM_WINDOW_MAX",
        3,
    )


def resolve_supersession_asserter_weekly_max(config: dict[str, Any] | None) -> int:
    """Resolve the PER-ASSERTER weekly self-revision cap (issue athenaeum#715).

    "An asserter whose same-asserter auto-supersessions of single-source
    facts exceed 10/week corpus-wide has condition (a) suspended pending
    review" -- this is the 10. Unlike the per-claim limit, exceeding this
    suspends condition (a) for that asserter ENTIRELY (every claim), because
    the failure it catches is one sloppy or compromised writer drifting the
    corpus a little in many places rather than oscillating in one.

    Env ``ATHENAEUM_SUPERSESSION_ASSERTER_WEEKLY_MAX`` > yaml
    ``librarian.supersession_asserter_weekly_max`` > ``10``.
    """
    return _resolve_positive_int_knob(
        config,
        "supersession_asserter_weekly_max",
        "ATHENAEUM_SUPERSESSION_ASSERTER_WEEKLY_MAX",
        10,
    )


def resolve_person_registry_root(knowledge_dir: Path, config: dict[str, Any] | None) -> Path:
    """Resolve the on-disk root :class:`athenaeum.person_registry.PersonRegistry`
    scans for ``type: person`` pages (issue athenaeum#1183).

    Default: ``<knowledge_dir>/wiki`` — the SAME directory
    :class:`athenaeum.models.EntityIndex` already scans. This is deliberate
    backward compatibility: athenaeum#1183 demotes ``type: person`` pages out of
    the general entity-index NAME keys (see
    :data:`athenaeum.models.DEMOTED_NAME_MATCH_TYPES`), but does not itself
    move a single file — a person page keeps living wherever it already
    lives on disk, under ``wiki/`` by default, so this resolver has to keep
    pointing there for :class:`~athenaeum.person_registry.PersonRegistry`
    to find anything. An operator who relocates person pages out of
    ``wiki/`` (a corpus-layout change this module does not perform itself)
    sets ``person_registry.root`` (relative paths resolve against
    *knowledge_dir*; an absolute path is used as-is) to repoint this
    WITHOUT a code change.

    No env override: unlike a run-level budget knob, this is a structural
    corpus-layout fact an operator sets once (if ever), not a per-invocation
    dial — so it is yaml-only.
    """
    if isinstance(config, dict):
        cfg = config.get("person_registry")
        if isinstance(cfg, dict):
            raw = cfg.get("root")
            if isinstance(raw, str) and raw.strip():
                candidate = Path(raw).expanduser()
                return candidate if candidate.is_absolute() else knowledge_dir / candidate
    return knowledge_dir / "wiki"


def _resolve_nested_rate(
    config: dict[str, Any] | None,
    *,
    env_var: str,
    section: str,
    subsection: str,
    yaml_key: str,
    default: float,
) -> float:
    """Shared body for a TWO-level-nested ``<section>.<subsection>.<yaml_key>``
    rate knob -- the float equivalent of :func:`_resolve_corrections_int`'s
    nesting, for a ``[0.0, 1.0]``-clamped value rather than a positive int.
    ``section``/``subsection``/``yaml_key`` are always passed as explicit
    literal arguments AT EACH CALLER'S OWN CALL SITE (mirroring
    :func:`_resolve_corrections_int`'s own docstring rationale exactly) so
    ``tests/test_config_resolver_parity_generic.py``'s static discovery
    sees the full chain in the correct parent-to-leaf order from a single
    call, rather than only the leaf (with the parent/section literals
    hidden inside this helper's own body, where discovery still finds them
    but in the wrong order).
    """

    def _clamp(value: float) -> float:
        return max(0.0, min(1.0, value))

    value = _env_number(env_var, float)
    if value is not None:
        return _clamp(value)
    if isinstance(config, dict):
        section_cfg = config.get(section)
        if isinstance(section_cfg, dict):
            subsection_cfg = section_cfg.get(subsection)
            if isinstance(subsection_cfg, dict):
                raw = subsection_cfg.get(yaml_key)
                if raw is not None and not isinstance(raw, bool):
                    try:
                        return _clamp(float(raw))
                    except (TypeError, ValueError):
                        pass
    return default


def resolve_auto_apply_proposals_disagreement_trigger(config: dict[str, Any] | None) -> float:
    """``librarian.auto_apply_proposals.disagreement_trigger`` (default 0.2).

    Issue athenaeum#2018 (athenaeum#719 Plan step 6): the auto-apply-threshold
    proposal drafter's trigger. :func:`athenaeum.calibration.calibration_summary`'s
    per-tier ``overturned / reviewed`` rate -- the share of audited T1-reject
    verdicts a human later overturned, i.e. judged the reject too strict --
    must reach this rate before
    :func:`athenaeum.auto_apply_proposals.run_auto_apply_proposal_detection`
    drafts a proposal to widen the corresponding
    :func:`athenaeum.resolutions.resolve_auto_apply_threshold_for` floor.
    Clamped to ``[0.0, 1.0]`` -- this is a rate, not a count.
    """
    return _resolve_nested_rate(
        config,
        env_var="ATHENAEUM_AUTO_APPLY_PROPOSALS_DISAGREEMENT_TRIGGER",
        section="librarian",
        subsection="auto_apply_proposals",
        yaml_key="disagreement_trigger",
        default=0.2,
    )


def resolve_auto_apply_proposals_widen_step(config: dict[str, Any] | None) -> float:
    """``librarian.auto_apply_proposals.widen_step`` (default 0.05).

    Issue athenaeum#2018 (athenaeum#719 Plan step 6): how far a single
    auto-apply-threshold proposal widens (LOWERS) the resolver action's
    current :func:`athenaeum.resolutions.resolve_auto_apply_threshold_for`
    floor when :func:`resolve_auto_apply_proposals_disagreement_trigger`'s
    rate is crossed. Deliberately small and additive, never multiplicative:
    a single approved proposal moves the floor one conservative step, not
    all the way to the disagreement rate itself -- the next detection pass
    proposes the next step if the signal persists. Clamped to ``[0.0,
    1.0]``.
    """
    return _resolve_nested_rate(
        config,
        env_var="ATHENAEUM_AUTO_APPLY_PROPOSALS_WIDEN_STEP",
        section="librarian",
        subsection="auto_apply_proposals",
        yaml_key="widen_step",
        default=0.05,
    )


# ---------------------------------------------------------------------------
# Tier-movement + policy-pack-edit proposals (issue athenaeum#2019, athenaeum#719 Plan step 6)
# ---------------------------------------------------------------------------


def resolve_tier_movement_proposals_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the tier-movement proposal drafter's opt-in (issue athenaeum#2019).
    DEFAULT OFF.

    Gates :func:`athenaeum.tier_movement_proposals.run_tier_movement_proposal_drafting`
    entirely — with this off, that function does no I/O at all (not even a
    read of the push-metrics ledgers). athenaeum#719's own DoD requires a
    self-tuning trigger to land dark behind a documented config key the
    operator enables deliberately, mirroring
    :func:`resolve_auto_supersession_enabled`'s shape exactly.

    Precedence: ``ATHENAEUM_TIER_MOVEMENT_PROPOSALS_ENABLED`` env
    (``1``/``true``/``yes``/``on``, case-insensitive) > yaml
    ``librarian.tier_movement_proposals_enabled`` > default ``False``. No
    seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    env_value = env_bool("ATHENAEUM_TIER_MOVEMENT_PROPOSALS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("tier_movement_proposals_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_tier_movement_window_days(config: dict[str, Any] | None) -> int:
    """Resolve the tier-movement proposal drafter's usage-window size, in
    days (issue athenaeum#2019).

    The trailing window :func:`athenaeum.usage_report.compute_usage_report`
    is queried over when deciding whether a claim's usage crosses the
    drafter's threshold. Precedence:
    ``ATHENAEUM_TIER_MOVEMENT_WINDOW_DAYS`` env > yaml
    ``librarian.tier_movement_window_days`` > ``30``. See
    :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config,
        "tier_movement_window_days",
        "ATHENAEUM_TIER_MOVEMENT_WINDOW_DAYS",
        30,
    )


def resolve_tier_movement_pushed_min(config: dict[str, Any] | None) -> int:
    """Resolve the tier-movement proposal drafter's minimum push count
    (issue athenaeum#2019).

    A claim pushed at least this many times in the window
    (:func:`resolve_tier_movement_window_days`) is a candidate for the
    "referenced at most X times" half of the threshold
    (:func:`resolve_tier_movement_referenced_max`) — both conditions must
    hold. Precedence: ``ATHENAEUM_TIER_MOVEMENT_PUSHED_MIN`` env > yaml
    ``librarian.tier_movement_pushed_min`` > ``5``. See
    :func:`_resolve_positive_int_knob` for the coercion contract.
    """
    return _resolve_positive_int_knob(
        config,
        "tier_movement_pushed_min",
        "ATHENAEUM_TIER_MOVEMENT_PUSHED_MIN",
        5,
    )


def resolve_tier_movement_referenced_max(config: dict[str, Any] | None) -> int:
    """Resolve the tier-movement proposal drafter's maximum referenced count
    (issue athenaeum#2019).

    A claim referenced AT MOST this many times (zero, by default — never
    actually used after being pushed) in the window is the "low value"
    half of the threshold. Precedence:
    ``ATHENAEUM_TIER_MOVEMENT_REFERENCED_MAX`` env > yaml
    ``librarian.tier_movement_referenced_max`` > ``0``. Unlike
    :func:`_resolve_positive_int_knob`'s siblings, ``0`` is the intended
    default and a valid operator override (an unused-but-pushed claim is
    EXACTLY the ``referenced_count == 0`` case), so this resolver accepts
    any non-negative int rather than rejecting ``<= 0``; a negative or
    non-int value (env or yaml) falls through to the default.
    """
    env = _env_number("ATHENAEUM_TIER_MOVEMENT_REFERENCED_MAX", int)
    if env is not None and env >= 0:
        return env
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("tier_movement_referenced_max")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                return raw
    return 0


def resolve_witness_attestation_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the witness-ledger attestation opt-in (issue athenaeum#2158). DEFAULT OFF.

    Gates :mod:`athenaeum.witness_attestation` entirely: with this off,
    :func:`athenaeum.transcript_receipts.write_receipt_for_origin` never
    loads the witness ledger and a ``user-stated`` classification
    is written exactly as it was before this issue existed — the
    ``correct_*`` authorship gate's live-classification decision is
    byte-identical, pinned by
    ``tests/test_transcript_receipts.py::TestGateFlagOffByteIdentical``.
    With it on, a ``user-stated`` claim is additionally checked against the
    hash-chained witness ledger (``docs/design/witness-ledger.md``); a hit
    upgrades the receipt's channel to ``witnessed``, and a miss is logged
    at WARNING with a ``witness_miss`` reason. Nothing gates on the result
    yet — this flag is intake-only. The gate, the readout, and the
    real-binary integration test are separate, later changes.

    Mirrors :func:`resolve_transcript_receipts_enabled`'s shape exactly: env
    ``ATHENAEUM_WITNESS_ATTESTATION_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.witness_attestation_enabled`` >
    default ``False``. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    Non-bool yaml values and unrecognized env strings log a warning and fall through to the next
    source.
    """
    env_value = env_bool("ATHENAEUM_WITNESS_ATTESTATION_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("witness_attestation_enabled")
            if isinstance(raw, bool):
                return raw
    return False


# ---------------------------------------------------------------------------
# Issue athenaeum#2156: `librarian.receipt_anchor.*` -- config surface for
# anchoring the witness-chain head and receipt-partition digests (see
# docs/design/witness-ledger.md "Anchoring" and athenaeum#2144 operator
# ruling 3). Six resolvers, kept together in one contiguous block appended
# at the end of this file (athenaeum#2158 is adding its own resolvers to
# this file concurrently; a shared end-of-file append point lets both
# lanes' diffs merge without conflict).
#
# Every nested segment below is read INLINE, in the resolver's own body,
# never through a shared helper -- so
# `tests/test_config_resolver_parity_generic.py`'s source-literal scan can
# see `librarian`/`receipt_anchor`/`<key>` (a factored-out lookup would
# hide the key and the resolver would read as dead to that gate), mirroring
# `resolve_receipt_signing_op_reference`'s identical note above. No seeds
# in `_DEFAULTS` (issue athenaeum#231).
#
# These five keys are the NIGHTLY anchoring path's config surface
# (athenaeum#2040, out of scope here). The two anchor paths athenaeum#2156
# itself ships -- the `UserPromptSubmit` hook's periodic spawn and the
# `session-end` anchor step, both in `athenaeum.claude_code_adapter` --
# use the witness package's own env-based configuration: the hook never loads
# athenaeum.yaml at all (it is a latency-sensitive per-prompt hook), and
# session-end's own constraint is a wall-clock budget, not adapter
# selection. These resolvers exist so the nightly lane, this parity gate,
# and `docs/reference/configuration.md` have a documented, discoverable
# home for the five knobs the design names, ahead of athenaeum#2040 wiring
# them to a consumer.
# ---------------------------------------------------------------------------


class ReceiptAnchorConfigError(ValueError):
    """An unknown ``librarian.receipt_anchor.adapters`` entry, or a
    malformed ``ots_calendars``/``ots_block_source`` (issue athenaeum#2156).

    Raised rather than silently dropping the value — mirrors
    :class:`ReceiptSealerConfigError`'s reasoning exactly: a typo in a
    security/evidence knob that silently disabled an anchor source would be
    invisible after the fact.
    """


#: Accepted ``librarian.receipt_anchor.adapters`` entries (issue
#: athenaeum#2156). They are the witness package's timestamping methods.
#: ``local-clock`` is the mandatory fallback and is always present in
#: :func:`resolve_receipt_anchor_adapters`'s return value even when absent
#: from an explicit list; ``opentimestamps`` is the optional network source.
RECEIPT_ANCHOR_ADAPTERS = ("local-clock", "opentimestamps")

#: Default OpenTimestamps calendars (issue athenaeum#2156) — a copy of the
#: witness package's own default calendar list rather than an import: this
#: module is the import root of nearly every CLI command, and the optional
#: ``athenaeum-witness`` distribution must not be needed just to resolve
#: one yaml default.
DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS = (
    "https://a.pool.opentimestamps.org",
    "https://b.pool.opentimestamps.org",
    "https://a.pool.eternitywall.com",
)

#: Default public block explorer for full OpenTimestamps verification
#: (issue athenaeum#2156) — a copy of the witness package's default, for
#: the same reason.
DEFAULT_RECEIPT_ANCHOR_OTS_BLOCK_SOURCE = "https://blockstream.info/api"


def resolve_receipt_anchor_adapters(config: dict[str, Any] | None) -> list[str]:
    """Resolve which anchoring adapters the nightly anchoring path
    (athenaeum#2040) should submit to (issue athenaeum#2156). DEFAULT
    ``["local-clock"]``.

    ``librarian.receipt_anchor.adapters`` must be a non-empty list drawn
    from :data:`RECEIPT_ANCHOR_ADAPTERS`; any other value, or an unknown
    entry, raises :class:`ReceiptAnchorConfigError` rather than silently
    dropping it (mirrors :func:`resolve_receipt_sealer`'s "never falls back
    to off" discipline). ``"local-clock"`` — the mandatory fallback — is
    ALWAYS present in the returned list: appended if the operator's own
    list omitted it, kept in its given position otherwise. Duplicate
    entries collapse to one. yaml only, no env override.
    """
    raw: Any = None
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _receipt_anchor = _librarian.get("receipt_anchor")
            if isinstance(_receipt_anchor, dict):
                raw = _receipt_anchor.get("adapters")
    if raw is None:
        return ["local-clock"]
    if not isinstance(raw, list) or not raw:
        raise ReceiptAnchorConfigError(
            f"librarian.receipt_anchor.adapters: expected a non-empty list "
            f"drawn from {list(RECEIPT_ANCHOR_ADAPTERS)}, got {raw!r}"
        )
    adapters: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or entry not in RECEIPT_ANCHOR_ADAPTERS:
            raise ReceiptAnchorConfigError(
                f"librarian.receipt_anchor.adapters: unknown adapter {entry!r}; "
                f"expected one of {list(RECEIPT_ANCHOR_ADAPTERS)}"
            )
        if entry not in adapters:
            adapters.append(entry)
    if "local-clock" not in adapters:
        adapters.append("local-clock")
    return adapters


def resolve_receipt_anchor_ots_calendars(config: dict[str, Any] | None) -> list[str]:
    """Resolve the OpenTimestamps calendar URLs the nightly anchoring path
    (athenaeum#2040) submits to (issue athenaeum#2156). DEFAULT the three
    public pools (:data:`DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS`).

    ``librarian.receipt_anchor.ots_calendars`` must be a non-empty list of
    non-empty strings; any other shape raises
    :class:`ReceiptAnchorConfigError`. yaml only, no env override — an
    operator who wants a per-invocation override uses the
    ``athenaeum-witness anchor`` command's own flags directly.
    """
    raw: Any = None
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _receipt_anchor = _librarian.get("receipt_anchor")
            if isinstance(_receipt_anchor, dict):
                raw = _receipt_anchor.get("ots_calendars")
    if raw is None:
        return list(DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS)
    if not isinstance(raw, list) or not raw or not all(
        isinstance(item, str) and item for item in raw
    ):
        raise ReceiptAnchorConfigError(
            f"librarian.receipt_anchor.ots_calendars: expected a non-empty "
            f"list of URL strings, got {raw!r}"
        )
    return list(raw)


def resolve_receipt_anchor_ots_block_source(config: dict[str, Any] | None) -> str:
    """Resolve the Esplora-compatible block explorer the nightly anchoring
    path's full Bitcoin verification reads (issue athenaeum#2156). DEFAULT
    the public block explorer
    (:data:`DEFAULT_RECEIPT_ANCHOR_OTS_BLOCK_SOURCE`).

    ``librarian.receipt_anchor.ots_block_source`` — ``"offline"`` is a
    valid value here too, the same sentinel the witness package recognizes
    (no network access at all). yaml only, no env override.
    """
    raw: Any = None
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _receipt_anchor = _librarian.get("receipt_anchor")
            if isinstance(_receipt_anchor, dict):
                raw = _receipt_anchor.get("ots_block_source")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return DEFAULT_RECEIPT_ANCHOR_OTS_BLOCK_SOURCE


def resolve_receipt_anchor_timeout_seconds(config: dict[str, Any] | None) -> float:
    """Resolve the per-adapter network timeout, in seconds, for the
    nightly anchoring path (issue athenaeum#2156). DEFAULT ``10``.

    ``librarian.receipt_anchor.timeout_seconds``. yaml only, no env
    override. Any positive int or float is accepted; anything else
    (including a non-positive value, or a bool — ``bool`` is an ``int``
    subclass in Python, so it is rejected explicitly rather than silently
    accepted as ``0``/``1`` seconds) falls back to the default rather than
    raising — a malformed timeout is a nuisance, not a security knob,
    unlike ``adapters`` above.
    """
    raw: Any = None
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _receipt_anchor = _librarian.get("receipt_anchor")
            if isinstance(_receipt_anchor, dict):
                raw = _receipt_anchor.get("timeout_seconds")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    return 10.0


def resolve_witness_ledger_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the witness-ledger NIGHTLY opt-in (issue athenaeum#2040). DEFAULT OFF.

    Gates :func:`athenaeum.witness_anchor.run_nightly_anchor` entirely at
    its librarian call site: with this off, a nightly run writes nothing
    under ``wiki/_witness_anchors/`` or
    ``wiki/_transcript_receipts/_seals/anchors/``, makes no calendar call,
    and is byte-identical to a run from before this issue existed. That is
    the epic's migration rule (athenaeum#2144, "Migration and rollback"):
    every behaviour except the in-session anchoring cadence is behind a
    flag that defaults off, and rollback is turning the flag off.

    **One knob, two readers.** ``ATHENAEUM_WITNESS_LEDGER_ENABLED`` is the
    SAME env var the ``UserPromptSubmit`` hook reads
    (``athenaeum.claude_code_adapter._witness_ledger_enabled``) — the
    witness ledger being on is one fact, not two. Both read it through :func:`env_bool`, so ``1``
    and ``true`` arm the hook and the nightly run alike; this resolver adds
    the yaml home the nightly needs (the hook never loads ``athenaeum.yaml``).
    An operator who sets ``true`` (the documented value) gets both.

    Precedence: ``ATHENAEUM_WITNESS_LEDGER_ENABLED`` env
    (``1``/``true``/``yes``/``on``, case-insensitive) > yaml
    ``librarian.witness_ledger_enabled`` > default ``False``. No seed in
    ``_DEFAULTS`` (issue athenaeum#231). Non-bool yaml values and
    unrecognized env strings log a warning and fall through to the next source, exactly like
    :func:`resolve_witness_attestation_enabled`.
    """
    env_value = env_bool("ATHENAEUM_WITNESS_LEDGER_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("witness_ledger_enabled")
            if isinstance(raw, bool):
                return raw
    return False


# ---------------------------------------------------------------------------
# Issue athenaeum#2333 (TG5): `librarian.witness.keys` -- the operator-declared
# witness-signing key registry. Appended here, at the end of the file, per
# this module's own established convention (see the `librarian.receipt_
# anchor.*` block above) of giving a concurrently-landing lane's resolver its
# own append point so two lanes' diffs don't collide on the same hunk.
#
# NAMING NOTE (recorded for the lane report): today's witness config is
# FLAT -- `librarian.witness_attestation_enabled` / `librarian.
# witness_ledger_enabled` above -- there is no existing `librarian.
# witness.*` nested family. Issue athenaeum#2333 names `librarian.witness.keys`
# explicitly, so this resolver INTRODUCES that nested family rather than
# joining one that already existed; the two flat keys are left exactly as
# they are (no migration asked for, none performed).
# ---------------------------------------------------------------------------


#: The signing-key strength vocabulary, weakest to strongest (issue
#: athenaeum#2333): ``none``, then the witness package's device-key storage
#: tiers (issue athenaeum#3307). A copy, not an import: this module has no
#: ``athenaeum_witness`` import. Bound to the package's own tier list by
#: `tests/test_witness_keys_config.py::test_strengths_match_witness_tiers`.
WITNESS_KEY_STRENGTHS: tuple[str, ...] = (
    "none",
    "file",
    "keychain",
    "hardware",
)


def resolve_witness_keys(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Resolve the operator-declared witness-signing key registry at
    ``librarian.witness.keys`` (issue athenaeum#2333, TG5). DEFAULT ``{}``.

    .. code-block:: yaml

        librarian:
          witness:
            keys:
              ed25519:abcdef0123456789:
                public_key: "<standard base64 of the raw 32-byte Ed25519 public key>"
                strength: keychain

    Each entry is one enrolled witness DEVICE key (the key that certifies
    each session's signing key; see the witness package's
    ``make_enrolment``). ``public_key`` is standard base64 of the RAW
    Ed25519 public-key bytes -- never PEM, never OpenSSH wire format -- the
    encoding the witness package's ``TrustedKey`` takes. ``strength`` must
    be one of :data:`WITNESS_KEY_STRENGTHS` (the storage tier the key was
    enrolled at); this is the key's REGISTERED strength,
    independent of (and the yardstick for) whatever strength a ledger line
    signed by it claims -- see :meth:`athenaeum.witness_attestation.
    AttestationIndex.verified_strength`.

    Yaml only -- a signing-key registry is not an emergency override -- and
    strictly defensive, per-entry: a ``key_id`` that is not a non-empty
    string, a value that is not a mapping, a ``public_key`` that is
    missing / not a string / not valid base64 (leading/trailing whitespace
    stripped first -- a yaml scalar commonly carries it, and it must not
    turn a correctly-declared key into a dropped one) / not exactly 32
    bytes once decoded, or a ``strength`` outside
    :data:`WITNESS_KEY_STRENGTHS` drops that ONE entry rather than the
    whole map (or raising) -- one operator typo must not silently disable
    every OTHER registered key. Default ``{}``: with no declared keys,
    no witness-ledger signature is checked at all, and every line's
    verified strength is ``none``.

    **Every per-entry drop is LOUD** (``logger.warning``, naming the
    ``key_id``), matching this module's own malformed-value policy (see
    the module docstring's "Malformed-env-value policy" -- the same
    WARN-and-fall-back posture applied here to a malformed YAML entry
    rather than a malformed env var). An operator who declares a key that
    silently fails to register, with every line it signs reading back as
    unverified and no log line anywhere explaining why, cannot fix what
    they cannot see.
    """
    if not isinstance(config, dict):
        return {}
    librarian = config.get("librarian")
    if not isinstance(librarian, dict):
        return {}
    witness = librarian.get("witness")
    if not isinstance(witness, dict):
        return {}
    raw = witness.get("keys")
    if not isinstance(raw, dict):
        return {}
    keys: dict[str, dict[str, Any]] = {}
    for key_id, entry in raw.items():
        if not isinstance(key_id, str) or not key_id.strip():
            logger.warning(
                "librarian.witness.keys: key id %r is not a non-empty string -- dropping "
                "(issue athenaeum#2333)",
                key_id,
            )
            continue
        if not isinstance(entry, dict):
            logger.warning(
                "librarian.witness.keys[%r]: entry is not a mapping -- dropping (issue "
                "athenaeum#2333)",
                key_id,
            )
            continue
        raw_public_key = entry.get("public_key")
        strength = entry.get("strength")
        if not isinstance(raw_public_key, str) or not raw_public_key.strip():
            logger.warning(
                "librarian.witness.keys[%r]: public_key is missing or empty -- dropping "
                "(issue athenaeum#2333)",
                key_id,
            )
            continue
        if not isinstance(strength, str) or strength not in WITNESS_KEY_STRENGTHS:
            logger.warning(
                "librarian.witness.keys[%r]: strength %r is not one of %s -- dropping "
                "(issue athenaeum#2333)",
                key_id,
                strength,
                list(WITNESS_KEY_STRENGTHS),
            )
            continue
        try:
            public_key = base64.b64decode(raw_public_key.strip(), validate=True)
        except (ValueError, TypeError):
            logger.warning(
                "librarian.witness.keys[%r]: public_key is not valid base64 -- dropping "
                "(issue athenaeum#2333)",
                key_id,
            )
            continue
        if len(public_key) != 32:
            logger.warning(
                "librarian.witness.keys[%r]: public_key decodes to %d bytes, expected "
                "32 -- dropping (issue athenaeum#2333)",
                key_id,
                len(public_key),
            )
            continue
        keys[key_id.strip()] = {"public_key": public_key, "strength": strength}
    return keys


# ---------------------------------------------------------------------------
# Issue athenaeum#2330 (TG2): config surface for the trust-graph pairwise
# source-override edges `athenaeum.trust_graph.compare_sources` consults.
# No caller is wired in this slice (TG3/`corrections.py`, TG4/`resolutions.py`
# are later slices, per the issue's "Out of scope") -- these two resolvers
# exist so the knobs have a documented, discoverable home ahead of that
# wiring, the same "resolver lands before its caller" shape the six
# `receipt_anchor` resolvers above have ahead of athenaeum#2040. Appended at
# the end of this file per this module's own stated convention just above
# (a shared end-of-file append point lets concurrent lanes' diffs merge
# without conflict; athenaeum#2158 made the same point for its own block).
#
# `athenaeum.trust_graph` is imported lazily, inside each resolver body,
# rather than at module scope: this module's `select = ["E", ...]` ruff
# config flags a non-top-of-file module-level import (E402), and adding a
# new top-level import here would mean editing the shared import block at
# the head of this file instead of only appending -- exactly the merge-
# conflict surface the end-of-file convention exists to avoid.
# ---------------------------------------------------------------------------


def resolve_source_trust_enabled(config: dict[str, Any] | None) -> bool:
    """Experimental: may change or be removed without a deprecation cycle; the
    trust-graph design is under reconsideration. Do not build on it.

    Resolve the trust-graph pairwise-override feature flag (issue
    athenaeum#2330). DEFAULT ``False``.

    ``librarian.source_trust_enabled``. Yaml only, no env override -- an
    operator overriding source precedence for a domain is a deliberate,
    reviewed change to evidence ranking, not an emergency knob. Non-bool
    yaml values fall back to the default, same policy as
    :func:`resolve_witness_attestation_enabled`. No seed in ``_DEFAULTS``
    (issue athenaeum#231). This is the flag the (not-yet-wired) TG3/TG4
    callers will gate on before consulting `source_trust_edges` at all --
    this slice adds no caller, so the flag currently has no effect on any
    existing behaviour.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("source_trust_enabled")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_source_trust_edges(config: dict[str, Any] | None) -> tuple[Any, ...]:
    """Experimental: may change or be removed without a deprecation cycle; the
    trust-graph design is under reconsideration. Do not build on it.

    Resolve the operator-declared pairwise source-trust edges (issue
    athenaeum#2330) that `athenaeum.trust_graph.compare_sources` consults.
    DEFAULT ``()`` (empty tuple).

    ``librarian.source_trust_edges`` -- a list of mappings, each shaped::

        domain: {entity_type: ..., field: ..., evidence_kind: ...}
        over: "<type>[:<ref>]"
        under: "<type>[:<ref>]"
        note: "<optional operator commentary>"

    Each returned element is an ``athenaeum.trust_graph.SourceTrustEdge``.

    Yaml only. Defensive at the TOP level only: a missing or non-list
    ``librarian.source_trust_edges`` silently resolves to the empty tuple,
    the same policy every other resolver in this module uses for an absent
    knob. Each PRESENT entry, by contrast, is FAIL-LOUD: it is parsed by
    :func:`athenaeum.trust_graph.parse_edge`, which raises
    :class:`athenaeum.trust_graph.TrustGraphConfigError` (a ``ValueError``
    subclass) on a malformed edge -- a non-dict entry, an ``api`` selector
    with no ``:ref``, or a ``domain.evidence_kind`` outside
    :data:`athenaeum.trust_graph.EVIDENCE_KINDS` -- exactly the "never
    silently drop a typo in an evidence-ranking knob" policy
    :class:`ReceiptAnchorConfigError` states above for anchoring adapters.
    This resolver deliberately does NOT catch that exception: an operator
    error here changes which source wins a conflict, so it must surface
    loudly at config load, never get swallowed into "as if the edge were
    never declared".

    Also runs the load-time lint the issue requires: once every entry
    parses, :func:`athenaeum.trust_graph.find_contradictory_edges` finds
    any two edges that contradict each other (``A over B`` and ``B over A``)
    in an overlapping domain, and this resolver logs one ``logger.warning``
    per contradictory pair, naming both edges' positions and descriptions.
    The lint only warns -- it never raises and never drops an edge;
    ``compare_sources`` itself is what resolves a live contradiction to
    ``incomparable`` at comparison time (the actual correctness guarantee),
    so this warning is purely an early, load-time heads-up for the
    operator who wrote the contradiction. No seed in ``_DEFAULTS`` (issue
    athenaeum#231).
    """
    from athenaeum import trust_graph

    raw: Any = None
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            raw = _librarian.get("source_trust_edges")
    if not isinstance(raw, list):
        return ()
    edges = tuple(trust_graph.parse_edge(entry) for entry in raw)
    for i, j in trust_graph.find_contradictory_edges(edges):
        logger.warning(
            "librarian.source_trust_edges: edge[%d] (%s) contradicts edge[%d] "
            "(%s) in an overlapping domain -- compare_sources will resolve "
            "any claim both apply to as 'incomparable'",
            i,
            edges[i].describe(),
            j,
            edges[j].describe(),
        )
    return edges


#: Frontmatter keys a ``structured_upsert`` entry may never name: they are the
#: page's identity and access envelope, and the upsert contract is that none of
#: them ever changes (issue athenaeum#2360). ``updated`` is excluded too: the
#: upsert stamps it itself, and only when something actually changed.
STRUCTURED_UPSERT_PROTECTED_KEYS = frozenset({"uid", "type", "created", "access", "updated"})

#: Provenance keys the ``remember`` MCP tool itself stamps onto a write's
#: frontmatter when its caller omits ``sources`` (issue athenaeum#2587):
#: ``source`` is the wiki-level scalar default
#: (``mcp_server._DEFAULT_INFERRED_SOURCE`` / ``_REMOTE_INFERRED_SOURCE``),
#: and ``model``/``originSessionId`` are the extras
#: ``mcp_server._default_inferred_extras`` adds alongside it. A pre-structured
#: raw that arrives this way (the common, caller-unchanged path) carries all
#: three whether or not the type's own config declares them, so every
#: structured-upsert type accepts them unconditionally rather than requiring
#: every deployment config to repeat the same three-key boilerplate. They are
#: never merged onto the page (the page's own ``created``/``access``/``uid``
#: already carry the page's provenance) -- accepted and silently dropped,
#: exactly like a declared ``keep_keys`` entry with no page value to keep.
STRUCTURED_UPSERT_PROVENANCE_KEYS = frozenset({"model", "originSessionId", "source"})


@dataclass(frozen=True)
class StructuredUpsertSpec:
    """One entity type's resolved ``librarian.structured_upsert.<type>`` entry.

    Pure data, no behaviour: :mod:`athenaeum.structured_upsert` interprets it.
    ``sections`` is the canonical H2 order; ``replace_sections`` and
    ``append_sections`` hold casefolded names that are a subset of it (a
    section in neither is only ever inserted when absent). ``drop_sections``
    pairs a casefolded trigger-section set with a casefolded drop-section set:
    when the raw carries non-empty content for ANY trigger section, EVERY drop
    section is removed from the page outright (not merely left stale) --
    unlike ``replace_sections``/``append_sections``, a drop section need not
    be listed in ``sections`` at all, since it is naming an OLD layout being
    retired, not a destination the new layout still writes to. ``ordered_keys``
    pairs a frontmatter key with its rank-ordered value list (lowest to
    highest); a value never moves down.
    """

    sections: tuple[str, ...] = ()
    replace_sections: frozenset[str] = frozenset()
    append_sections: frozenset[str] = frozenset()
    drop_sections: tuple[tuple[frozenset[str], frozenset[str]], ...] = ()
    union_keys: tuple[str, ...] = ()
    set_keys: tuple[str, ...] = ()
    ordered_keys: tuple[tuple[str, tuple[str, ...]], ...] = ()
    keep_keys: tuple[str, ...] = ()


def _structured_upsert_str_list(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    out: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip() and item.strip() not in out:
            out.append(item.strip())
    return tuple(out)


def resolve_structured_upsert(
    config: dict[str, Any] | None = None,
) -> dict[str, StructuredUpsertSpec]:
    """Resolve ``librarian.structured_upsert`` (issue athenaeum#2360).

    Maps an entity ``type`` to the deterministic merge rules the tier-0
    structured upsert applies when a pre-structured raw of that type names a
    uid that already exists in the wiki. A type that is not listed here is
    untouched: every other path behaves exactly as before.

    Per type, all keys optional: ``sections`` (canonical H2 order),
    ``replace_sections`` (replaced when the raw's section is non-empty),
    ``append_sections`` (raw lines not already present are appended),
    ``drop_sections`` (section replace/drop rules, below), ``union_keys``
    (list-valued frontmatter keys, set-unioned), ``set_keys`` (scalar
    frontmatter keys, overwritten when the raw's value is non-empty),
    ``ordered_keys`` (key to a low-to-high value list; a value never moves
    down the list), and ``keep_keys`` (keys whose raw value is deliberately
    ignored: the page's value always wins, for example a first-seen date
    that must never be overwritten).

    ``drop_sections`` is a list of ``{when_any: [...], drop: [...]}`` rules:
    when the raw carries non-empty content for any section named in
    ``when_any`` (each must also be listed in ``sections`` -- it is a
    destination the new layout writes to), every section named in ``drop``
    is removed from the page outright, even one not listed in ``sections``
    at all (it is naming an OLD layout being retired, not a destination the
    new layout still writes to). This is what lets a page's section layout
    actually CHANGE shape on upsert, rather than only ever gain sections
    alongside whatever was already there.

    A raw whose frontmatter carries a key outside the identity keys, the
    provenance keys the ``remember`` MCP tool itself stamps (``model``,
    ``originSessionId``, ``source`` -- accepted on every type, unconditionally,
    and never merged onto the page), and these configured lists is refused
    rather than having the key silently dropped, so every OTHER key a
    producer writes must be named in one of the lists.

    Validation never raises: a non-dict entry, a type name that is not a
    non-empty string, a ``replace_sections``/``append_sections`` name absent
    from ``sections``, or a malformed/empty ``drop_sections`` rule (not a
    dict, no ``when_any`` section actually listed in ``sections``, or no
    ``drop`` section named) is dropped (logged at WARNING) rather than
    half-applied. The identity keys ``uid``, ``type``, ``created``, ``access``
    and ``updated`` are stripped from every key list, so no config can make
    the upsert rewrite them. Missing or malformed config returns an empty
    mapping.

    Worked example -- converting a recipe page from an ``Ingredients``/
    ``Steps`` layout to a household ``Shopping``/``Prep``/``Cooking``/``Serve``
    layout, the deployment config an operator applies after this lands (the
    exact shape this repo's engine stays agnostic to; nothing here knows the
    word "recipe")::

        librarian:
          structured_upsert:
            recipe:
              sections: [Shopping, "Check pantry", Prep, Cooking, Serve, Notes, Source]
              append_sections: [Notes, Source]
              drop_sections:
                - when_any: [Shopping, "Check pantry", Prep, Cooking, Serve]
                  drop: [Ingredients, Steps]
              set_keys: [recipe_format]
    """
    out: dict[str, StructuredUpsertSpec] = {}
    if not isinstance(config, dict):
        return out
    lib = config.get("librarian")
    if not isinstance(lib, dict):
        return out
    section = lib.get("structured_upsert")
    if not isinstance(section, dict):
        return out
    for etype, entry in section.items():
        if not isinstance(etype, str) or not etype.strip() or not isinstance(entry, dict):
            logger.warning(
                "librarian.structured_upsert: ignoring malformed entry %r "
                "(want a non-empty type name mapping to a dict)",
                etype,
            )
            continue
        sections = _structured_upsert_str_list(entry.get("sections"))
        folded = {s.casefold() for s in sections}
        replace = _structured_upsert_str_list(entry.get("replace_sections"))
        append = _structured_upsert_str_list(entry.get("append_sections"))
        stray = [s for s in (*replace, *append) if s.casefold() not in folded]
        if stray:
            logger.warning(
                "librarian.structured_upsert.%s: ignoring replace/append "
                "section(s) %s not listed in `sections`",
                etype.strip(),
                stray,
            )
        drop_rules: list[tuple[frozenset[str], frozenset[str]]] = []
        raw_drop_rules = entry.get("drop_sections")
        if isinstance(raw_drop_rules, list):
            for rule in raw_drop_rules:
                if not isinstance(rule, dict):
                    logger.warning(
                        "librarian.structured_upsert.%s: ignoring drop_sections "
                        "entry %r (want a dict with `when_any` and `drop`)",
                        etype.strip(),
                        rule,
                    )
                    continue
                when_any = _structured_upsert_str_list(rule.get("when_any"))
                drop = _structured_upsert_str_list(rule.get("drop"))
                stray_trigger = [s for s in when_any if s.casefold() not in folded]
                if stray_trigger:
                    logger.warning(
                        "librarian.structured_upsert.%s: ignoring drop_sections "
                        "`when_any` section(s) %s not listed in `sections`",
                        etype.strip(),
                        stray_trigger,
                    )
                trigger = frozenset(s.casefold() for s in when_any if s.casefold() in folded)
                if not trigger or not drop:
                    logger.warning(
                        "librarian.structured_upsert.%s: ignoring drop_sections "
                        "entry %r (needs at least one `when_any` section listed "
                        "in `sections` and at least one `drop` section)",
                        etype.strip(),
                        rule,
                    )
                    continue
                drop_rules.append((trigger, frozenset(s.casefold() for s in drop)))
        elif raw_drop_rules is not None:
            logger.warning(
                "librarian.structured_upsert.%s: ignoring `drop_sections` (want a list)",
                etype.strip(),
            )
        ordered: list[tuple[str, tuple[str, ...]]] = []
        raw_ordered = entry.get("ordered_keys")
        if isinstance(raw_ordered, dict):
            for key, ranks in raw_ordered.items():
                rank_tuple = _structured_upsert_str_list(ranks)
                if (
                    isinstance(key, str)
                    and key.strip()
                    and key.strip() not in STRUCTURED_UPSERT_PROTECTED_KEYS
                    and rank_tuple
                ):
                    ordered.append((key.strip(), rank_tuple))

        def _keys(name: str, _entry: dict[str, Any] = entry) -> tuple[str, ...]:
            return tuple(
                k
                for k in _structured_upsert_str_list(_entry.get(name))
                if k not in STRUCTURED_UPSERT_PROTECTED_KEYS
            )

        out[etype.strip()] = StructuredUpsertSpec(
            sections=sections,
            replace_sections=frozenset(s.casefold() for s in replace if s.casefold() in folded),
            append_sections=frozenset(s.casefold() for s in append if s.casefold() in folded),
            drop_sections=tuple(drop_rules),
            union_keys=_keys("union_keys"),
            set_keys=_keys("set_keys"),
            ordered_keys=tuple(ordered),
            keep_keys=_keys("keep_keys"),
        )
    return out


def resolve_serve_profile(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str | None:
    """Resolve the serve-time profile preset (issue athenaeum#2383).

    Returns a validated :data:`athenaeum.remote_policy.VALID_SERVE_PROFILES`
    member, or ``None`` for no profile — which keeps every existing install
    unchanged. ``remote`` is the one profile today: it presets the serve-time
    tool allowlist and the excluded-fields pin for a server exposed to a
    third-party host (see :mod:`athenaeum.remote_policy`).

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` — the ``athenaeum serve --profile`` flag.
    - ``ATHENAEUM_SERVE_PROFILE`` — env var.
    - ``serve.profile`` — yaml string.
    - ``None`` — no profile.

    Raises :class:`athenaeum.remote_policy.RemotePolicyError` on an
    unrecognized value rather than warning and falling back, so
    ``athenaeum serve`` exits non-zero at startup instead of serving a WIDER
    surface than the operator asked for — the same fail-loud posture
    :func:`resolve_screening` takes for the other serve-time safety pin, and
    the documented exception to this module's warn-and-fall-back policy for
    a knob whose silent default has a safety cost. No seed in ``_DEFAULTS``
    so the code default stays reachable.
    """
    from athenaeum.remote_policy import VALID_SERVE_PROFILES, RemotePolicyError

    raw: str | None = None
    source = "serve.profile"
    if cli_value is not None:
        raw = cli_value
        source = "--profile"
    else:
        env = os.environ.get("ATHENAEUM_SERVE_PROFILE")
        if env is not None:
            raw = env
            source = "ATHENAEUM_SERVE_PROFILE"
        elif isinstance(config, dict):
            serve_cfg = config.get("serve")
            if isinstance(serve_cfg, dict):
                candidate = serve_cfg.get("profile")
                if isinstance(candidate, str):
                    raw = candidate
                elif candidate is not None:
                    # A non-string value (`serve.profile: true`, a number, a
                    # list) must not fall through to "no profile": that would
                    # serve the FULL surface on a typo, the one direction a
                    # safety pin must never fail in. Same fail-loud rule as
                    # `resolve_serve_sensitive_reads` below. (Seer review on
                    # PR athenaeum#2416.)
                    raise RemotePolicyError(
                        f"serve.profile={candidate!r} must be a string naming "
                        f"one of {sorted(VALID_SERVE_PROFILES)}."
                    )

    if raw is None or not raw.strip():
        # An explicitly EMPTY value at any tier means "no profile", matching
        # `resolve_audience`'s empty-means-unset convention rather than
        # erroring on a blank flag.
        return None
    profile = raw.strip().lower()
    if profile not in VALID_SERVE_PROFILES:
        raise RemotePolicyError(
            f"{source}={raw!r} is not a valid serve profile; expected one of "
            f"{sorted(VALID_SERVE_PROFILES)}."
        )
    return profile


def resolve_serve_tools(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> frozenset[str] | None:
    """Resolve the serve-time tool ALLOWLIST (issue athenaeum#2383).

    Returns the set of MCP tool names this server process may register, or
    ``None`` for no allowlist (every tool, the existing behaviour). A tool
    outside a non-``None`` allowlist is never registered, so it is ABSENT
    from ``tools/list`` rather than present and refusing — see
    :mod:`athenaeum.remote_policy`.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` — the ``athenaeum serve --tools`` flag's comma-separated
      value.
    - ``ATHENAEUM_SERVE_TOOLS`` — comma-separated env var.
    - ``serve.tools`` — a yaml list (or comma string).
    - ``None`` — no allowlist.

    Names are trimmed and case-folded but NOT validated here: whether a name
    is a real tool is only knowable from what ``create_server`` actually
    registers, so that check lives at startup in
    :meth:`athenaeum.remote_policy.RemotePolicy.validate_tool_names` rather
    than against a constant in this module that could drift. An explicitly
    EMPTY value resolves to ``None`` (no allowlist) for the same reason
    :func:`resolve_audience` treats a blank flag as unset — to narrow the
    served surface you must name at least one tool. No seed in ``_DEFAULTS``.
    """
    if cli_value is not None:
        names = _normalize_audience_roles(cli_value.split(","))
        return frozenset(names) or None

    env = os.environ.get("ATHENAEUM_SERVE_TOOLS")
    if env is not None:
        names = _normalize_audience_roles(env.split(","))
        return frozenset(names) or None

    if isinstance(config, dict):
        serve_cfg = config.get("serve")
        if isinstance(serve_cfg, dict):
            raw = serve_cfg.get("tools")
            if isinstance(raw, str):
                return frozenset(_normalize_audience_roles(raw.split(","))) or None
            if raw is not None and not isinstance(raw, (list, tuple, set)):
                # Fail loud rather than fall through to "no allowlist": a
                # `serve.tools: recall` typo'd as a scalar non-string, or a
                # mapping, would otherwise serve the FULL tool set. Same rule
                # as `resolve_serve_profile`. An EMPTY list stays "unset" --
                # that is this knob's documented convention, not a typo.
                from athenaeum.remote_policy import RemotePolicyError

                raise RemotePolicyError(
                    f"serve.tools={raw!r} must be a list of tool names or a "
                    "comma-separated string."
                )
            return frozenset(_normalize_audience_roles(raw)) or None
    return None


def resolve_serve_sensitive_reads(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> bool | None:
    """Resolve the serve-time sensitive-reads pin (issues athenaeum#2383, athenaeum#3163).

    Returns ``True`` (sensitive values are resolvable, the historical
    behaviour), ``False`` (withheld), or ``None`` for "not set" — which lets
    :func:`athenaeum.remote_policy.build_remote_policy` fall back to the
    active profile's default (``off`` under ``remote``) and keeps a server
    with no serve-time pins at all unchanged. A plain ``bool`` could not
    express that third state.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` — the ``athenaeum serve --sensitive-reads`` flag.
    - ``ATHENAEUM_SERVE_SENSITIVE_READS`` — env var.
    - ``serve.sensitive_reads`` — yaml string.
    - ``None`` — not set.

    The names this setting had before its rename are removed and each is
    refused with the replacement named: the ``ATHENAEUM_SERVE_EXCLUDED_FIELDS``
    env var and the ``serve.excluded_fields`` yaml key (see
    ``_REMOVED_CONFIG_KEYS``). The ``--excluded-fields`` flag is refused by
    ``cli.main`` before any parser runs (athenaeum#3378).

    The vocabulary is the words ``off`` / ``on``
    (:data:`athenaeum.remote_policy.VALID_SENSITIVE_READS_VALUES`), not a
    bool, so YAML's permissive truthiness cannot quietly pick a side on a
    PII-egress boundary; anything else raises
    :class:`athenaeum.remote_policy.RemotePolicyError` and
    ``athenaeum serve`` exits non-zero, exactly as
    :func:`resolve_serve_profile` does. No seed in ``_DEFAULTS``.
    """
    from athenaeum.remote_policy import (
        VALID_SENSITIVE_READS_VALUES,
        RemotePolicyError,
    )

    if isinstance(config, dict):
        legacy_serve_cfg = config.get("serve")
        if isinstance(legacy_serve_cfg, dict) and "excluded_fields" in legacy_serve_cfg:
            raise RemotePolicyError(
                _REMOVED_CONFIG_KEYS["serve.excluded_fields"]
            )

    legacy_env = os.environ.get("ATHENAEUM_SERVE_EXCLUDED_FIELDS")
    if legacy_env is not None:
        raise RemotePolicyError(
            "ATHENAEUM_SERVE_EXCLUDED_FIELDS was removed in 0.33.0; use "
            "ATHENAEUM_SERVE_SENSITIVE_READS (same values)."
        )

    raw: str | None = None
    source = "serve.sensitive_reads"
    if cli_value is not None:
        raw = cli_value
        source = "--sensitive-reads"
    else:
        env = os.environ.get("ATHENAEUM_SERVE_SENSITIVE_READS")
        if env is not None:
            raw = env
            source = "ATHENAEUM_SERVE_SENSITIVE_READS"
        elif isinstance(config, dict):
            serve_cfg = config.get("serve")
            if isinstance(serve_cfg, dict):
                candidate = serve_cfg.get("sensitive_reads")
                if isinstance(candidate, str):
                    raw = candidate
                elif candidate is not None:
                    # A bare `serve.sensitive_reads: false` is YAML's bool, not
                    # this knob's vocabulary. Reject it rather than guessing
                    # which of off/on the operator meant -- a wrong guess here
                    # is a PII egress.
                    raise RemotePolicyError(
                        f"serve.sensitive_reads={candidate!r} must be one of "
                        f"{list(VALID_SENSITIVE_READS_VALUES)} (as a quoted "
                        "string), not a YAML boolean."
                    )

    if raw is None or not raw.strip():
        # An explicitly EMPTY value at any tier means "not set", matching
        # `resolve_serve_profile` and `resolve_audience` rather than erroring
        # on the `ATHENAEUM_SERVE_SENSITIVE_READS=` unset idiom.
        return None
    value = raw.strip().lower()
    if value not in VALID_SENSITIVE_READS_VALUES:
        raise RemotePolicyError(
            f"{source}={raw!r} is not a valid sensitive-reads setting; "
            f"expected one of {list(VALID_SENSITIVE_READS_VALUES)}."
        )
    return value == "on"


# Issue athenaeum#2382: the `athenaeum serve` transport knobs. Appended at EOF
# per this module's own convention, and each reads its nested yaml path INLINE
# (`config.get("serve")` then `.get("<leaf>")`) rather than through a shared
# helper, so the path is discoverable from each resolver's own source.
# `stdio` stays the shipped default, so an install that sets none of these
# three keys resolves exactly the behaviour that predates the HTTP transport.


#: The closed vocabulary ``serve.transport`` / ``ATHENAEUM_SERVE_TRANSPORT``
#: accept (issue athenaeum#2382). ``stdio`` is the historical transport (one
#: server process per client, spoken over the process's own stdin/stdout);
#: ``http`` is FastMCP's streamable-HTTP transport, which BINDS A SOCKET and
#: is therefore opt-in. Deliberately NOT the wider set FastMCP itself accepts
#: (``sse``, and ``streamable-http`` as a second spelling of ``http``): the
#: deprecated SSE transport is not supported, and a duplicate spelling would
#: only widen the surface the loopback guard has to cover.
SERVE_TRANSPORTS: tuple[str, ...] = ("stdio", "http")

#: Default serve transport (issue athenaeum#2382) — what an install that names
#: no transport gets. ``stdio`` binds nothing and is reachable only by its own
#: parent process, which is why it, and not ``http``, is the default.
DEFAULT_SERVE_TRANSPORT = "stdio"

#: Default HTTP bind address (issue athenaeum#2382): the IPv4 loopback
#: address. A default of ``0.0.0.0`` would make a bare ``--transport http``
#: publish an unauthenticated knowledge store on every interface, so the
#: default is the narrowest address that still works — and widening it is
#: refused outright until an auth issuer is configured, by the loopback bind
#: guard in ``athenaeum serve`` itself.
DEFAULT_SERVE_HOST = "127.0.0.1"

#: Default HTTP port (issue athenaeum#2382). 8000 is FastMCP's own default, so
#: an operator who has read FastMCP's documentation sees the port they expect;
#: athenaeum resolves it here rather than leaving it unset for FastMCP to
#: default, so the value is reportable, and overridable in ``athenaeum.yaml``,
#: before anything binds.
DEFAULT_SERVE_PORT = 8000


def resolve_serve_transport(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str:
    """Resolve the ``athenaeum serve`` transport (issue athenaeum#2382).

    Precedence follows the repo convention CLI > env > yaml > default — the
    same shape :func:`resolve_audience` uses for the sibling ``serve``
    section's audience pin:

    - ``cli_value`` — the ``--transport`` flag.
    - ``ATHENAEUM_SERVE_TRANSPORT`` — env var.
    - ``serve.transport`` — yaml.
    - :data:`DEFAULT_SERVE_TRANSPORT` (``stdio``).

    The value is filtered against the closed vocabulary
    :data:`SERVE_TRANSPORTS` (case-insensitive, whitespace-trimmed). An
    out-of-vocabulary value at any tier WARNs and falls through to the next
    tier, per this module's malformed-value policy (see
    :func:`_env_number`). The fallback direction is the safe one here:
    every rejected value eventually lands on ``stdio``, which binds no
    socket, so a typo cannot start a listener.
    """
    yaml_value: object = None
    if isinstance(config, dict):
        serve_cfg = config.get("serve")
        if isinstance(serve_cfg, dict):
            yaml_value = serve_cfg.get("transport")
    for tier, raw in (
        ("--transport", cli_value),
        ("ATHENAEUM_SERVE_TRANSPORT", os.environ.get("ATHENAEUM_SERVE_TRANSPORT")),
        ("serve.transport", yaml_value),
    ):
        if raw is None:
            continue
        if isinstance(raw, str) and raw.strip().lower() in SERVE_TRANSPORTS:
            return raw.strip().lower()
        logger.warning(
            "Ignoring %s=%r (expected one of %s); falling back.",
            tier,
            raw,
            ", ".join(SERVE_TRANSPORTS),
        )
    return DEFAULT_SERVE_TRANSPORT


def resolve_serve_host(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str:
    """Resolve the HTTP-transport bind address (issue athenaeum#2382).

    Precedence CLI > env > yaml > default, matching
    :func:`resolve_serve_transport`:

    - ``cli_value`` — the ``--host`` flag.
    - ``ATHENAEUM_SERVE_HOST`` — env var.
    - ``serve.host`` — yaml.
    - :data:`DEFAULT_SERVE_HOST` (``127.0.0.1``).

    The value is returned verbatim (whitespace-trimmed) and is deliberately
    NOT validated here. This resolver answers only "which address did the
    operator ask for"; whether that address may be bound with no auth issuer
    configured is a separate, security-bearing decision, made by the loopback
    bind guard in the ``serve`` command itself. Keeping the two
    apart is what stops a mistyped or hostile address from falling back to
    the loopback default and binding something nobody asked for — a resolver
    that "corrected" it would make the refusal unreachable. Ignored entirely
    under the ``stdio`` transport, which binds nothing.
    """
    yaml_value: object = None
    if isinstance(config, dict):
        serve_cfg = config.get("serve")
        if isinstance(serve_cfg, dict):
            yaml_value = serve_cfg.get("host")
    for raw in (
        cli_value,
        os.environ.get("ATHENAEUM_SERVE_HOST"),
        yaml_value,
    ):
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return DEFAULT_SERVE_HOST


def resolve_serve_port(
    config: dict[str, Any] | None,
    cli_value: int | None = None,
) -> int:
    """Resolve the HTTP-transport TCP port (issue athenaeum#2382).

    Precedence CLI > env > yaml > default, matching
    :func:`resolve_serve_transport`:

    - ``cli_value`` — the ``--port`` flag.
    - ``ATHENAEUM_SERVE_PORT`` — env var.
    - ``serve.port`` — yaml.
    - :data:`DEFAULT_SERVE_PORT` (``8000``).

    Only a port in the usable TCP range 1-65535 is accepted; a non-numeric,
    ``bool``, or out-of-range value at any tier WARNs and falls through to
    the next, per this module's malformed-value policy. Port 0 — which asks
    the kernel for an arbitrary free port — is deliberately NOT accepted:
    nobody can connect to a port they were never told, so a server whose
    address changes on every restart is not something configuration should
    be able to express. Ignored entirely under the ``stdio`` transport,
    which binds nothing.
    """
    yaml_value: object = None
    if isinstance(config, dict):
        serve_cfg = config.get("serve")
        if isinstance(serve_cfg, dict):
            yaml_value = serve_cfg.get("port")
    for tier, raw in (
        ("--port", cli_value),
        ("ATHENAEUM_SERVE_PORT", _env_number("ATHENAEUM_SERVE_PORT", int)),
        ("serve.port", yaml_value),
    ):
        if raw is None:
            continue
        if isinstance(raw, bool) or not isinstance(raw, int):
            logger.warning("Ignoring %s=%r (expected an integer port); falling back.", tier, raw)
            continue
        if not 1 <= raw <= 65535:
            logger.warning("Ignoring %s=%r (expected a port in 1-65535); falling back.", tier, raw)
            continue
        return raw
    return DEFAULT_SERVE_PORT


# Issue athenaeum#2384: the four `athenaeum serve` OAuth 2.1 resource-server
# knobs. Appended at EOF per this module's own convention, next to the
# athenaeum#2382 transport knobs above. Every key here is THREE segments deep
# (`serve.auth.<leaf>`), and each resolver spells all three out INLINE in its
# own body -- `config.get("serve", {})`, then `.get("auth", {})`, then the
# leaf -- rather than sharing an outer-section helper.
# `tests/test_config_resolver_parity_generic.py::test_yaml_key_is_actually_read`
# discovers a resolver's yaml path from the string literals in that resolver's
# OWN source, so a shared helper holding the outer two segments would leave no
# resolver naming `serve` or `auth` and the discovered yaml path would be a
# bare leaf -- read as dead. The repetition is what the gate is for.
#
# `None` from all four is the shipped default: no auth, and the transport
# child's non-loopback bind refusal stays unconditional.


def resolve_serve_auth_issuer(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str | None:
    """Resolve the OAuth authorization server issuer (issue athenaeum#2384).

    Returns the issuer identifier whose signatures this resource server
    trusts -- the value a bearer token's ``iss`` claim must carry, and the
    base the JSON Web Key Set URI is derived from
    (:data:`athenaeum.serve_auth.JWKS_PATH`). ``None`` means no auth is
    configured, which is the shipped default and keeps
    ``athenaeum serve --transport http`` refusing every non-loopback bind.

    athenaeum never issues a token. Setting this names someone ELSE's
    authorization server; see ``docs/modules/mcp.md``.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` -- the ``athenaeum serve --auth-issuer`` flag.
    - ``ATHENAEUM_SERVE_AUTH_ISSUER`` -- env var.
    - ``serve.auth.issuer`` -- yaml string.
    - ``None`` -- no auth.

    Raises :class:`athenaeum.serve_auth.ServeAuthError` on a non-string yaml
    value rather than falling through to ``None``. Falling through is the
    unsafe direction for this one knob specifically: ``None`` here is what
    LIFTS nothing and keeps the loopback-only refusal, but a half-read issuer
    next to a configured resource would make the whole block look unset. The
    URL itself is validated once, with the resource, by
    :func:`athenaeum.serve_auth.build_serve_auth`. No seed in ``_DEFAULTS``.
    """
    from athenaeum.serve_auth import ServeAuthError

    if cli_value is not None:
        return cli_value.strip() or None

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_ISSUER")
    if env is not None:
        return env.strip() or None

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                candidate = auth_cfg.get("issuer")
                if isinstance(candidate, str):
                    return candidate.strip() or None
                if candidate is not None:
                    raise ServeAuthError(
                        f"serve.auth.issuer={candidate!r} must be a string "
                        "naming the authorization server's issuer URL."
                    )
    return None


def resolve_serve_auth_resource(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str | None:
    """Resolve this server's canonical public resource URL (issue athenaeum#2384).

    Returns the URL that IS this process's audience: the value every bearer
    token's ``aud`` claim must carry, the ``resource`` advertised in RFC 9728
    protected resource metadata, and the identifier a client passes as the
    ``resource`` parameter when it asks the authorization server for a token.
    One process serves exactly one audience (decision D3), which is why this
    is a serve-time pin and not a per-request value.

    It is NEVER read back from a token claim or a request parameter. A token
    that carries an audience-like claim naming something broader is still
    served this process's pin -- see
    :mod:`athenaeum.serve_auth`'s module docstring.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` -- the ``athenaeum serve --auth-resource`` flag.
    - ``ATHENAEUM_SERVE_AUTH_RESOURCE`` -- env var.
    - ``serve.auth.resource`` -- yaml string.
    - ``None`` -- no auth.

    Raises :class:`athenaeum.serve_auth.ServeAuthError` on a non-string yaml
    value, for the same reason :func:`resolve_serve_auth_issuer` does. No seed
    in ``_DEFAULTS``.
    """
    from athenaeum.serve_auth import ServeAuthError

    if cli_value is not None:
        return cli_value.strip() or None

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_RESOURCE")
    if env is not None:
        return env.strip() or None

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                candidate = auth_cfg.get("resource")
                if isinstance(candidate, str):
                    return candidate.strip() or None
                if candidate is not None:
                    raise ServeAuthError(
                        f"serve.auth.resource={candidate!r} must be a string "
                        "naming this server's canonical public URL."
                    )
    return None


def resolve_serve_auth_allowed_identities(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> frozenset[str] | None:
    """Resolve the identity allowlist (issue athenaeum#2384).

    Returns the set of ``sub`` values and issuer-verified email addresses
    permitted to use this server, case-folded and de-duplicated, or ``None``
    when nothing is configured. A verified token whose identity is not in the
    set is refused with the same 401 an invalid token gets, so the endpoint is
    not an oracle for the allowlist.

    An EMPTY value resolves to ``None``, not to the empty set: the two would
    be indistinguishable here, and the distinction is drawn one level up --
    :func:`athenaeum.serve_auth.build_serve_auth` refuses an empty allowlist
    outright when any other ``serve.auth.*`` pin IS set, rather than reading
    it as "every identity the issuer vouches for". That is the one reading a
    typo produces, and on a public authorization server it means everyone who
    can sign up.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` -- the ``--auth-allowed-identities`` flag's
      comma-separated value.
    - ``ATHENAEUM_SERVE_AUTH_ALLOWED_IDENTITIES`` -- comma-separated env var.
    - ``serve.auth.allowed_identities`` -- a yaml list (or comma string).
    - ``None`` -- no allowlist configured.

    Raises :class:`athenaeum.serve_auth.ServeAuthError` on a yaml value that
    is neither a list nor a string, and on a list entry that is not a string.
    No seed in ``_DEFAULTS``.
    """
    from athenaeum.serve_auth import ServeAuthError, normalize_identities

    if cli_value is not None:
        return normalize_identities(cli_value.split(",")) or None

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_ALLOWED_IDENTITIES")
    if env is not None:
        return normalize_identities(env.split(",")) or None

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                raw = auth_cfg.get("allowed_identities")
                if isinstance(raw, str):
                    return normalize_identities(raw.split(",")) or None
                if isinstance(raw, (list, tuple, set)):
                    return normalize_identities(raw) or None
                if raw is not None:
                    raise ServeAuthError(
                        f"serve.auth.allowed_identities={raw!r} must be a list "
                        "of `sub` values / email addresses, or a "
                        "comma-separated string."
                    )
    return None


def resolve_serve_auth_allowed_clients(
    config: dict[str, Any] | None,
) -> list[object] | None:
    """Resolve the optional client allowlist (issue athenaeum#2602).

    Returns the raw ``serve.auth.allowed_clients`` entries, or ``None`` when
    the key is absent. ``None`` means the client is not consulted at all --
    the behaviour before this setting existed. When it is set, a verified
    token must name a listed client in its ``azp`` or ``client_id`` claim or
    it is refused with the same 401 an invalid token gets; a token naming
    neither (or two different ones) is refused too, so the allowlist fails
    closed. Client ids are matched exactly, without case folding.

    Each entry is a client id string, or a mapping
    ``{id: <client id>, read_only: true}``. A ``read_only`` client has the
    write scope withheld even when its token carries it, so it can call read
    tools only, and the write tools are left out of its ``tools/list``. The
    cap only narrows: it never grants a scope the token lacks.

    yaml only: a list of entries, or a comma-separated string of ids (all
    with full access). There is no environment variable and no flag, because
    neither has a shape for the per-client ``read_only`` cap.

    Entries are validated, and an empty list refused, by
    :func:`athenaeum.serve_auth.build_serve_auth`. Raises
    :class:`athenaeum.serve_auth.ServeAuthError` here on a value that is
    neither a list nor a string. No seed in ``_DEFAULTS``.
    """
    from athenaeum.serve_auth import ServeAuthError

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                raw = auth_cfg.get("allowed_clients")
                if isinstance(raw, str):
                    return [part.strip() for part in raw.split(",") if part.strip()]
                if isinstance(raw, (list, tuple)):
                    return list(raw)
                if raw is not None:
                    raise ServeAuthError(
                        f"serve.auth.allowed_clients={raw!r} must be a list of "
                        "client ids (or `{id: ..., read_only: true}` mappings), "
                        "or a comma-separated string."
                    )
    return None


def resolve_serve_auth_scopes(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> dict[str, str] | None:
    """Resolve the read/write scope names (issue athenaeum#2384).

    Returns ``{"read": <name>, "write": <name>}`` -- the OAuth scope a caller
    must hold to invoke a read tool and a write tool respectively -- or
    ``None`` to take :data:`athenaeum.serve_auth.DEFAULT_READ_SCOPE` /
    :data:`athenaeum.serve_auth.DEFAULT_WRITE_SCOPE`. The read/write class of
    each tool is NOT configurable: it is read off the tool's own MCP
    ``readOnlyHint`` annotation at registration, so it cannot drift from what
    the server actually serves.

    A mapping is the yaml spelling; a ``read=<name>,write=<name>`` string is
    the CLI/env spelling. Both roles are required in both spellings --
    :func:`athenaeum.serve_auth.parse_scope_pair` refuses a single name rather
    than applying it to both roles, because that would make the read scope
    sufficient for every write tool.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` -- the ``--auth-scopes`` flag.
    - ``ATHENAEUM_SERVE_AUTH_SCOPES`` -- env var, same ``read=,write=`` form.
    - ``serve.auth.scopes`` -- a yaml mapping (or the same string form).
    - ``None`` -- the default pair.

    Raises :class:`athenaeum.serve_auth.ServeAuthError` on anything it cannot
    read as a complete pair, rather than falling back to the defaults: a
    deployment that renamed its scopes and typo'd the rename would otherwise
    silently enforce ``athenaeum:read``/``athenaeum:write``, which its
    authorization server never issues, and every tool call would fail for a
    reason the operator cannot see from the configuration. No seed in
    ``_DEFAULTS``.
    """
    from athenaeum.serve_auth import parse_scope_pair

    if cli_value is not None:
        return parse_scope_pair(cli_value, "--auth-scopes") if cli_value.strip() else None

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_SCOPES")
    if env is not None:
        return parse_scope_pair(env, "ATHENAEUM_SERVE_AUTH_SCOPES") if env.strip() else None

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                raw = auth_cfg.get("scopes")
                if raw is not None:
                    return parse_scope_pair(raw, "serve.auth.scopes")
    return None


def resolve_serve_auth_max_token_lifetime(
    config: dict[str, Any] | None,
    cli_value: int | None = None,
) -> int | None:
    """Resolve the optional access-token lifetime ceiling (issue athenaeum#2599).

    Seconds, positive. When set, a token whose ``exp - iat`` exceeds it is
    refused, and so is one with no ``iat`` whose ``exp`` is further than this
    from now. ``None`` (the default) sets no ceiling.

    Precedence CLI > env > yaml > default: ``cli_value``,
    ``ATHENAEUM_SERVE_AUTH_MAX_TOKEN_LIFETIME``, ``serve.auth.max_token_lifetime``.
    Raises :class:`athenaeum.serve_auth.ServeAuthError` on a non-positive or
    non-integer value rather than ignoring it. No seed in ``_DEFAULTS``.
    """
    from athenaeum.serve_auth import parse_seconds

    if cli_value is not None:
        return parse_seconds(cli_value, "--auth-max-token-lifetime", minimum=1)

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_MAX_TOKEN_LIFETIME")
    if env is not None and env.strip():
        return parse_seconds(env, "ATHENAEUM_SERVE_AUTH_MAX_TOKEN_LIFETIME", minimum=1)

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                raw = auth_cfg.get("max_token_lifetime")
                if raw is not None:
                    return parse_seconds(raw, "serve.auth.max_token_lifetime", minimum=1)
    return None


def resolve_serve_auth_clock_leeway(
    config: dict[str, Any] | None,
    cli_value: int | None = None,
) -> int:
    """Resolve the ``nbf`` / ``iat`` clock-skew leeway in seconds (issue athenaeum#2599).

    A token whose ``nbf`` or ``iat`` is later than now plus this is refused.
    Non-negative; ``0`` means no tolerance. Default
    :data:`athenaeum.serve_auth.DEFAULT_CLOCK_LEEWAY` (60). It does not widen
    ``exp``: an expired token is refused regardless.

    Precedence CLI > env > yaml > default: ``cli_value``,
    ``ATHENAEUM_SERVE_AUTH_CLOCK_LEEWAY``, ``serve.auth.clock_leeway``.
    Raises :class:`athenaeum.serve_auth.ServeAuthError` on a negative or
    non-integer value. No seed in ``_DEFAULTS``.
    """
    from athenaeum.serve_auth import DEFAULT_CLOCK_LEEWAY, parse_seconds

    if cli_value is not None:
        return parse_seconds(cli_value, "--auth-clock-leeway", minimum=0)

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_CLOCK_LEEWAY")
    if env is not None and env.strip():
        return parse_seconds(env, "ATHENAEUM_SERVE_AUTH_CLOCK_LEEWAY", minimum=0)

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                raw = auth_cfg.get("clock_leeway")
                if raw is not None:
                    return parse_seconds(raw, "serve.auth.clock_leeway", minimum=0)
    return DEFAULT_CLOCK_LEEWAY


def resolve_serve_auth_jwks_uri(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> str | None:
    """Resolve the optional explicit JSON Web Key Set URL (issue athenaeum#2601).

    When set it is used verbatim, with no discovery. ``None`` (the default)
    means: discover ``jwks_uri`` from the issuer's metadata, else derive
    :data:`athenaeum.serve_auth.JWKS_PATH` under the issuer. The URL is
    validated as an absolute http(s) URL by
    :func:`athenaeum.serve_auth.build_serve_auth`.

    Precedence CLI > env > yaml > default: ``cli_value``,
    ``ATHENAEUM_SERVE_AUTH_JWKS_URI``, ``serve.auth.jwks_uri``. Raises
    :class:`athenaeum.serve_auth.ServeAuthError` on a non-string yaml value.
    No seed in ``_DEFAULTS``.
    """
    from athenaeum.serve_auth import ServeAuthError

    if cli_value is not None:
        return cli_value.strip() or None

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_JWKS_URI")
    if env is not None and env.strip():
        return env.strip()

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                candidate = auth_cfg.get("jwks_uri")
                if isinstance(candidate, str):
                    return candidate.strip() or None
                if candidate is not None:
                    raise ServeAuthError(
                        f"serve.auth.jwks_uri={candidate!r} must be a string "
                        "holding an absolute http(s) URL."
                    )
    return None


def resolve_serve_auth_jwks_refetch_interval(
    config: dict[str, Any] | None,
    cli_value: int | None = None,
) -> int:
    """Resolve the minimum seconds between unknown-``kid`` key-set fetches (issue athenaeum#2601).

    A token whose ``kid`` is not in the cached key set triggers a fetch; at
    most one such fetch happens per interval, and further unknown-``kid``
    tokens inside it are refused without one. Non-negative (``0`` disables the
    throttle); default
    :data:`athenaeum.serve_auth.DEFAULT_JWKS_REFETCH_INTERVAL` (60).

    Precedence CLI > env > yaml > default: ``cli_value``,
    ``ATHENAEUM_SERVE_AUTH_JWKS_REFETCH_INTERVAL``,
    ``serve.auth.jwks_refetch_interval``. Raises
    :class:`athenaeum.serve_auth.ServeAuthError` on a negative or non-integer
    value. No seed in ``_DEFAULTS``.
    """
    from athenaeum.serve_auth import DEFAULT_JWKS_REFETCH_INTERVAL, parse_seconds

    if cli_value is not None:
        return parse_seconds(cli_value, "--auth-jwks-refetch-interval", minimum=0)

    env = os.environ.get("ATHENAEUM_SERVE_AUTH_JWKS_REFETCH_INTERVAL")
    if env is not None and env.strip():
        return parse_seconds(env, "ATHENAEUM_SERVE_AUTH_JWKS_REFETCH_INTERVAL", minimum=0)

    if isinstance(config, dict):
        serve_cfg = config.get("serve", {})
        if isinstance(serve_cfg, dict):
            auth_cfg = serve_cfg.get("auth", {})
            if isinstance(auth_cfg, dict):
                raw = auth_cfg.get("jwks_refetch_interval")
                if raw is not None:
                    return parse_seconds(raw, "serve.auth.jwks_refetch_interval", minimum=0)
    return DEFAULT_JWKS_REFETCH_INTERVAL


# ---------------------------------------------------------------------------
# Issue athenaeum#2472 -- `dedupe.strong_identifier_keys`. Appended here, at
# the end of the file, per this module's own established convention (see
# the `librarian.witness.*` block above) of giving a concurrently-landing
# lane's resolver its own append point so two lanes' diffs don't collide on
# the same hunk.
# ---------------------------------------------------------------------------


def resolve_strong_identifier_keys(config: dict[str, Any] | None) -> list[str] | None:
    """Resolve ``dedupe.strong_identifier_keys`` -- person-dedupe's
    strong-identifier + coalesced-namespace field names (issue athenaeum#2472).

    Person dedupe's HIGH-confidence vendor-enrichment signal hard-coded
    which frontmatter fields it treated as a strong identifier and which
    namespace fields it coalesced on merge. Which enrichment vendor a
    deployment uses is deployment policy, not engine behaviour, so those
    field names are supplied entirely through ``athenaeum.yaml``::

        dedupe:
          strong_identifier_keys:
            - apollo_id
            - apollo_headline
            - apollo_location
            - apollo_employment_history
            - current_title
            - current_company

    This is a deliberate, PERMANENT configurable default, not a temporary
    flag: the current Apollo fields above are the shipped default and
    documented example -- an unconfigured install reproduces today's
    behaviour exactly (see
    :data:`athenaeum.dedupe._DEFAULT_STRONG_IDENTIFIER_KEYS`, the one place
    that default list lives; this module does not import it, so it stays
    out of ``athenaeum.config``'s own import surface). The FIRST entry is
    the field :func:`athenaeum.dedupe.find_duplicate_persons` matches two
    pages on; every entry (including the first) is coalesced onto the
    canonical page in :func:`athenaeum.dedupe.merge_duplicate_persons`.

    Returns ``None`` when unset (key absent, ``dedupe`` missing or not a
    mapping, or the value is not a list) so the caller applies its OWN
    default -- unlike :func:`resolve_google_contact_keys`'s always-empty
    default, this knob's shipped default is non-empty, so "unset" and
    "explicitly emptied" must stay distinguishable here. An explicit empty
    list (``strong_identifier_keys: []``) resolves to ``[]``, which the
    caller takes literally: vendor strong-identifier matching and
    namespace coalescing are both disabled, with no error.
    """
    if not isinstance(config, dict):
        return None
    section = config.get("dedupe")
    if not isinstance(section, dict):
        return None
    raw = section.get("strong_identifier_keys")
    if not isinstance(raw, list):
        return None
    return [k.strip() for k in raw if isinstance(k, str) and k.strip()]


# ---------------------------------------------------------------------------
# Issue athenaeum#2197 -- `librarian.field_groups.<page_type>`. Appended
# here, at the end of the file, per this module's own established
# convention (see the `dedupe.strong_identifier_keys` block above) of
# giving a concurrently-landing lane's resolver its own append point so two
# lanes' diffs don't collide on the same hunk.
# ---------------------------------------------------------------------------


def resolve_page_type_field_groups(
    config: dict[str, Any] | None,
) -> dict[str, dict[str, tuple[str, ...]]]:
    """Resolve ``librarian.field_groups`` -- per page type, the declared
    single-valued field groups a misfit can fire against
    (``librarian.field_groups.<page_type>.<group_name>``, a list of field
    names).

    A field group names a set of frontmatter fields that, together, hold
    ONE record's worth of data for a page -- a second, distinct record's
    values competing for the same fields is a misfit the structured-upsert
    merge (:mod:`athenaeum.structured_upsert`) must not silently overwrite,
    interleave, or drop (see that module's ``field_group_misfits`` output;
    issue athenaeum#2197).

    Example -- a deployment whose CRM importer flattens each person's deals
    onto `crm_*` frontmatter fields, and wants a misfit flagged the moment a
    second, different deal collides with the first::

        librarian:
          field_groups:
            person:
              deal:
                - crm_deal_name
                - crm_deal_amount
                - crm_deal_stage

    **Declared groups only -- there is no built-in grouping heuristic.** An
    importer-prefix default was considered and explicitly dropped as
    deployment policy (operator ruling 2026-11-13). A page type absent from
    this config -- or present with no groups -- has NO field groups, however
    related its field names look; the misfit path in
    :mod:`athenaeum.structured_upsert` never fires for it. Only fields also
    listed under that type's ``librarian.structured_upsert.<type>.set_keys``
    (:func:`resolve_structured_upsert`) are eligible: a field group names
    scalar, single-valued slots, not the list-valued ``union_keys`` this
    module's structured-upsert merge unions instead of overwriting.

    Validation never raises: a non-dict ``field_groups``/page-type/group
    entry, a non-string page type or group name, or a group with no
    non-empty string field names is dropped (logged at WARNING) rather than
    half-applied. Missing or malformed config returns an empty mapping, so
    every existing deployment is unaffected.
    """
    out: dict[str, dict[str, tuple[str, ...]]] = {}
    if not isinstance(config, dict):
        return out
    lib = config.get("librarian")
    if not isinstance(lib, dict):
        return out
    section = lib.get("field_groups")
    if not isinstance(section, dict):
        return out
    for page_type, groups in section.items():
        if not isinstance(page_type, str) or not page_type.strip() or not isinstance(groups, dict):
            logger.warning(
                "librarian.field_groups: ignoring malformed entry %r "
                "(want a non-empty page type mapping to a dict of groups)",
                page_type,
            )
            continue
        type_groups: dict[str, tuple[str, ...]] = {}
        for group_name, fields in groups.items():
            if not isinstance(group_name, str) or not group_name.strip():
                logger.warning(
                    "librarian.field_groups.%s: ignoring group with a "
                    "non-string or empty name: %r",
                    page_type.strip(),
                    group_name,
                )
                continue
            field_tuple = _structured_upsert_str_list(fields)
            if not field_tuple:
                logger.warning(
                    "librarian.field_groups.%s.%s: ignoring group with no "
                    "non-empty field names",
                    page_type.strip(),
                    group_name.strip(),
                )
                continue
            type_groups[group_name.strip()] = field_tuple
        if type_groups:
            out[page_type.strip()] = type_groups
    return out


# ---------------------------------------------------------------------------
# Issue athenaeum#2589 -- `librarian.shared_content_page_type`. Appended
# here, at the end of the file, per this module's own established
# convention (see `resolve_page_type_field_groups` above) of giving a
# concurrently-landing lane's resolver its own append point so two lanes'
# diffs don't collide on the same hunk.
# ---------------------------------------------------------------------------


def resolve_shared_content_page_type(config: dict[str, Any] | None) -> str:
    """Resolve ``librarian.shared_content_page_type`` -- the ONE page type,
    if any, a fold or recompile plan may mint a shared-content page as
    (issue athenaeum#2589 AC2).

    **Mechanism, not policy.** This resolver does not decide WHEN content is
    shared by two or more distinct subjects -- that judgement is made in
    code, elsewhere (:mod:`athenaeum.page_recompile_apply`'s handling of a
    ``shared:<group>`` disposition); this resolver only answers WHICH page
    type, if any, a deployment has opted a shared page into. **With nothing
    declared, the value is the empty string, and every caller treats that
    as "the mechanism is off": no shared page is ever minted, and a
    ``shared:<group>`` disposition downgrades to a plain ``child:<group>``
    instead** -- the same "re-planned without it" downgrade a
    ``shared:<group>`` disposition gets. Example::

        librarian:
          shared_content_page_type: relationship

    Validation never raises: a non-dict ``librarian`` section, a non-dict
    value nested there, or a non-string / empty
    ``shared_content_page_type``, all resolve to ``""`` rather than
    half-applying a malformed value -- the same fail-to-off posture every
    other knob in this module takes.
    """
    if not isinstance(config, dict):
        return ""
    lib = config.get("librarian")
    if not isinstance(lib, dict):
        return ""
    raw = lib.get("shared_content_page_type")
    if not isinstance(raw, str):
        return ""
    return raw.strip()


# ---------------------------------------------------------------------------
# Issue athenaeum#2603 -- `serve.audit_log`. Appended here, at the end of the
# file, per this module's own established convention (see the
# `dedupe.strong_identifier_keys` block above) of giving a concurrently
# landing lane's resolver its own append point so two lanes' diffs don't
# collide on the same hunk.
#
# One segment deep (`serve.audit_log`), same shape as `resolve_serve_profile`
# / `resolve_serve_tools` above -- `config.get("serve")` then `.get(...)` is
# spelled out INLINE in this resolver's own body, not through a shared
# "outer section" helper, for the same `test_yaml_key_is_actually_read`
# reason those two document.
# ---------------------------------------------------------------------------


def resolve_serve_audit_log(
    config: dict[str, Any] | None,
    cli_value: str | None = None,
) -> Path | None:
    """Resolve an explicit per-call remote-audit-log path override (issue athenaeum#2603).

    Returns the operator's override, or ``None`` to take the default --
    ``<cache_dir>/remote-audit.jsonl`` (see
    :func:`athenaeum.audit_log.default_audit_log_path`). This resolver only
    ever returns an explicit override or ``None``; folding ``None`` with the
    resolved cache directory is :func:`athenaeum.audit_log.resolve_audit_log_file`'s
    job, the same split :func:`resolve_spend_ledger_path` /
    :func:`athenaeum.spend.resolve_ledger_path` already use for the spend
    ledger, because the cache directory itself is not known inside this
    module's resolvers.

    One JSON line is appended per remote tool call -- a UTC timestamp, the
    verified caller's identity, the tool name, a digest of its arguments
    (never the argument text), the outcome, and which page uids came back
    (never page text). Only written under ``--transport http`` with
    ``serve.auth.*`` configured; stdio and an unauthenticated HTTP server
    write nothing here, as there is no verified caller to attribute a line
    to. See ``docs/guides/remote.md``.

    Precedence follows the repo convention CLI > env > yaml > default:

    - ``cli_value`` -- the ``athenaeum serve --audit-log`` flag.
    - ``ATHENAEUM_SERVE_AUDIT_LOG`` -- env var.
    - ``serve.audit_log`` -- yaml string.
    - ``None`` -- the default location under the cache directory.

    An empty string at any tier means "use the default", matching
    :func:`resolve_serve_profile`'s empty-means-unset convention, rather than
    resolving to a literal empty path.
    """
    if cli_value is not None:
        return Path(cli_value).expanduser() if cli_value.strip() else None

    env = os.environ.get("ATHENAEUM_SERVE_AUDIT_LOG")
    if env is not None:
        return Path(env).expanduser() if env.strip() else None

    if isinstance(config, dict):
        serve_cfg = config.get("serve")
        if isinstance(serve_cfg, dict):
            candidate = serve_cfg.get("audit_log")
            if isinstance(candidate, str) and candidate.strip():
                return Path(candidate).expanduser()
    return None


def parse_config_env(text: str) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines of a ``config.env`` into a plain dict.

    Blank lines, ``#`` comments and lines without ``=`` are skipped; keys and
    values are stripped. Pure string parsing: it reads no file and touches no
    environment (athenaeum#3385; the one parser behind the doctor and schedule
    readers, which differ only in how they treat an unreadable file).
    """
    out: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key:
            out[key] = value.strip()
    return out


# ---------------------------------------------------------------------------
# Resolvers for keys that used to be read outside this module. Each keeps the
# default and the behaviour of the read it replaces; the reading module calls
# the resolver (or re-exports the constant) instead of walking the mapping.
# ---------------------------------------------------------------------------

#: Run-level API call cap (``librarian.max_api_calls``).
DEFAULT_LIBRARIAN_MAX_API_CALLS = 800
#: Per-run intake batch size (``librarian.max_files``).
DEFAULT_LIBRARIAN_MAX_FILES = 50
#: Auto-memory clustering cosine cutoff (``librarian.cluster_threshold``).
DEFAULT_LIBRARIAN_CLUSTER_THRESHOLD = 0.55
#: Longest all-lowercase single token a create escalates instead of minting.
#: Inclusive of 7 so ``develop``, the longest named example, escalates.
DEFAULT_CREATE_NAME_ESCALATE_MAX_CHARS = 7


def resolve_auto_recall(config: dict[str, Any] | None) -> bool:
    """Resolve the top-level ``auto_recall`` switch -- per-turn recall on or off.

    The session-start hook caches this value as
    ``AUTO_RECALL`` in its cached settings file, which the per-turn hook reads (the hook-shell
    ``AUTO_RECALL`` variable overrides it for one session; see the environment
    reference). Accepts a yaml boolean or any of the on/off spellings
    (``1``/``true``/``yes``/``on``, ``0``/``false``/``no``/``off``, any case).
    An empty value reads as off and an unset or unrecognised one as on, which is
    how the per-turn hook reads the cached value.

    Precedence: yaml ``auto_recall`` > code default (on).
    """
    raw = config.get("auto_recall", True) if isinstance(config, dict) else True
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return True


def resolve_llm_provider(config: dict[str, Any] | None) -> str:
    """Resolve ``llm.provider`` -- which backend serves the LLM calls.

    Returns the configured name as written (surrounding whitespace removed),
    ``"api"`` when it is unset or blank. The caller lower-cases it and checks it
    against the set of known providers, so an unknown name is refused there
    rather than silently replaced. A per-knob choice made under the ``providers`` mapping
    is a separate setting and is resolved by the provider layer.

    Precedence: environment variable ``ATHENAEUM_LLM_PROVIDER`` > yaml
    ``llm.provider`` > code default (``"api"``).
    """
    raw = os.environ.get("ATHENAEUM_LLM_PROVIDER")
    if raw is None or not raw.strip():
        raw = None
        llm_cfg = config.get("llm") if isinstance(config, dict) else None
        if isinstance(llm_cfg, dict):
            candidate = llm_cfg.get("provider")
            if isinstance(candidate, str) and candidate.strip():
                raw = candidate
    if raw is None or not raw.strip():
        return "api"
    return raw.strip()


def _resolve_librarian_budget(
    config: dict[str, object] | None, key: str, env_name: str, default: int
) -> int:
    env = os.environ.get(env_name)
    if env is not None:
        try:
            value = int(env)
            if value >= 0:
                return value
        except (TypeError, ValueError):
            pass
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get(key)
            # bool is an int subclass: ``yes`` in yaml must not become a cap of 1.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                return raw
    return default


def resolve_max_api_calls(config: dict[str, object] | None = None) -> int:
    """Resolve ``librarian.max_api_calls`` -- the run-level API call cap.

    A run stops starting new work once it has made this many API calls, and the
    rest of the intake waits for the next run. The ``--max-api-calls`` flag, where
    a command offers it, wins over this setting. Negative, non-numeric and boolean
    values fall back to the default.

    Precedence: environment variable ``ATHENAEUM_MAX_API_CALLS`` > yaml
    ``librarian.max_api_calls`` > code default (``800``).
    """
    return _resolve_librarian_budget(
        config, "max_api_calls", "ATHENAEUM_MAX_API_CALLS", DEFAULT_LIBRARIAN_MAX_API_CALLS
    )


def resolve_max_files(config: dict[str, object] | None = None) -> int:
    """Resolve ``librarian.max_files`` -- the per-run intake batch size.

    A run stops after processing this many files; the rest wait for the next
    run. The ``--max-files`` flag, where a command offers it, wins over this
    setting. Negative, non-numeric and boolean values fall back to the default.

    Precedence: environment variable ``ATHENAEUM_MAX_FILES`` > yaml
    ``librarian.max_files`` > code default (``50``).
    """
    return _resolve_librarian_budget(
        config, "max_files", "ATHENAEUM_MAX_FILES", DEFAULT_LIBRARIAN_MAX_FILES
    )


def resolve_batch_mode(config: dict[str, object] | None = None) -> bool:
    """Resolve ``librarian.batch_mode`` -- submit LLM calls through the Batch API.

    Off by default. The ``--batch-mode`` flag, where a command offers it, wins
    over this setting. An unrecognised environment value is logged and ignored,
    and a non-boolean yaml value reads as off.

    Precedence: environment variable ``ATHENAEUM_BATCH_MODE`` > yaml
    ``librarian.batch_mode`` > code default (off).
    """
    env_value = env_bool("ATHENAEUM_BATCH_MODE", None)
    if env_value is not None:
        return env_value
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("batch_mode")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_cluster_threshold(config: dict[str, Any] | None = None) -> float:
    """Resolve ``librarian.cluster_threshold`` -- the auto-memory clustering cutoff.

    Two auto-memory files whose embeddings have at least this cosine similarity
    can land in the same cluster. A value that is not a number falls back to the
    default.

    Precedence: yaml ``librarian.cluster_threshold`` > code default (``0.55``).
    """
    librarian_cfg = config.get("librarian") if isinstance(config, dict) else None
    if not isinstance(librarian_cfg, dict):
        librarian_cfg = {}
    value = librarian_cfg.get("cluster_threshold")
    try:
        if value is None:
            return DEFAULT_LIBRARIAN_CLUSTER_THRESHOLD
        return float(value)
    except (TypeError, ValueError):
        return DEFAULT_LIBRARIAN_CLUSTER_THRESHOLD


def resolve_type_gate_allowed_types(config: dict[str, Any] | None = None) -> set[str] | None:
    """Resolve ``librarian.type_gate_allowed_types`` -- page types the exact-match tier may match.

    Unset, malformed or an empty list means no type gate: the exact-match tier
    matches every type. No allow-list ships by default, because the types a
    narrowing would keep or drop are only worth choosing after measuring a
    corpus. A non-empty list narrows matching to those types, plus every
    untyped key.

    Precedence: yaml ``librarian.type_gate_allowed_types`` > code default (no gate).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("type_gate_allowed_types")
            if isinstance(raw, list):
                allowed = {v.strip() for v in raw if isinstance(v, str) and v.strip()}
                if allowed:
                    return allowed
    return None


def resolve_type_gate_excluded_keys(config: dict[str, Any] | None = None) -> set[str] | None:
    """Resolve ``librarian.type_gate_excluded_keys`` -- index keys the exact-match tier never uses.

    An explicit set of index keys, matched case-insensitively, always dropped
    from exact matching whatever their page type. Unset or empty means no key is
    excluded.

    Precedence: yaml ``librarian.type_gate_excluded_keys`` > code default (none excluded).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("type_gate_excluded_keys")
            if isinstance(raw, list):
                excluded = {v.strip().lower() for v in raw if isinstance(v, str) and v.strip()}
                if excluded:
                    return excluded
    return None


def resolve_create_name_escalate_max_chars(config: dict[str, Any] | None = None) -> int:
    """Resolve ``librarian.create_name_escalate_max_chars`` -- the short-name escalation length.

    A create whose name is one all-lowercase token of at most this many
    characters is escalated for review instead of minted as a new page. Must be
    at least 1; non-numeric, non-positive, missing and boolean values fall back
    to the default.

    Precedence: yaml ``librarian.create_name_escalate_max_chars`` > code default (``7``).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("create_name_escalate_max_chars")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
    return DEFAULT_CREATE_NAME_ESCALATE_MAX_CHARS


def resolve_decisions_notify(config: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve ``decisions.notify`` -- the decision-queue push notifier block.

    Read from the per-user ``notify.yaml`` in the user's config directory, never
    from the corpus ``athenaeum.yaml``: a command named in a shared corpus would
    run on every clone, so a ``decisions.notify`` block found in the corpus
    config is refused with a warning. The block holds ``trigger``, ``payload``,
    ``daily_at``, ``quiet_hours``, ``min_interval_minutes`` and ``channels``;
    pass the loaded ``notify.yaml`` mapping. Returns the block, or an empty
    mapping when it is absent or not a mapping (push stays off).

    Precedence: per-user ``notify.yaml`` ``decisions.notify`` > code default (empty).
    """
    section = config.get("decisions") if isinstance(config, dict) else None
    block = section.get("notify") if isinstance(section, dict) else None
    return block if isinstance(block, dict) else {}
