# SPDX-License-Identifier: Apache-2.0
"""Athenaeum — open source knowledge management pipeline.

Contract: this is the package root; its ``__all__`` is the ONLY import
surface covered by semver compatibility guarantees. Everything exported here
is a thin re-export (init, top-level librarian entry points, and the handful
of :mod:`athenaeum.models` shapes/helpers callers need) — no logic lives in
this file itself.

Factoring rule: adding a name to ``__all__`` is a public-API commitment: do it
only for something a library consumer (not the CLI) genuinely needs, and keep
the list in sync with the imports above it. Most functionality is exercised
through the CLI subcommands (``athenaeum enumerate``, ``athenaeum recall``,
``athenaeum repair``, ``athenaeum dedupe``, ``athenaeum decisions``,
``athenaeum ingest-answers``, ``athenaeum ingest-merges``, etc.) — see
``README.md`` and ``athenaeum --help``. Internal modules (``contradictions``,
``merge``, ``clusters``, ``delta``, ``dedupe``, ``repair``, ``answers``,
``provenance``, ``resolutions``, ``json_utils``, ``retire``, ``owner``,
``transcript_verify``, ``wiki_dedupe``, ``storage``) are importable but not
part of the stable public surface; their signatures may change between minor
releases.

``athenaeum.storage.filestore`` (issue athenaeum#983, S8 of the whole-store adapter
design lock, ``docs/extending/whole-store-adapter-design.md`` §6/§9.2) is promoted
here only IN PART: the ``Store`` protocol's data/error types and the shipped
``FilesystemStore`` adapter are the published contract (see
``docs/extending/store-contract.md``), so those names are below. They are served
through the :mod:`athenaeum.storage` package, never by importing the submodule from
here. The rest of ``athenaeum.storage.filestore`` (the lease-primitive internals,
the artifact-registry catalogue and ``append_line_durable``) stays internal, same as
the module's own docstring states. The conformance harness a third-party adapter
author runs against their own implementation is a pytest-dependent test helper and
is not part of the installed package.

``athenaeum.bounce_join`` (issue athenaeum#2470) is promoted here only in
PART, same pattern as the file store above:
:func:`~athenaeum.bounce_join.deliverability_for_page`,
:func:`~athenaeum.bounce_join.join_identifier` and
:class:`~athenaeum.bounce_join.Deliverability` are the three symbols the
authorized-reader contract (``docs/extending/authorized-reader-contract.md``
§6) names, so those are below. :class:`~athenaeum.bounce_join.BounceJoin` —
``join_identifier``'s own return type — and the private ``_uid_of`` helper
stay internal: the issue that promoted this trio named exactly these three,
and a narrower public surface is a smaller stability promise than promoting
every type the reader API happens to touch. ``BounceJoin`` remains reachable
the same way any non-promoted type is, via
``athenaeum.bounce_join.BounceJoin`` directly — it is simply not re-exported
at the package root.

Import cost: every name above is re-exported **lazily** (PEP 562 module
``__getattr__``), and so is ``__version__``. This is load-bearing, not a
micro-optimisation. Eagerly importing :mod:`athenaeum.librarian` here pulled the
``anthropic`` SDK into *every* ``import athenaeum`` — ~440 ms on every invocation
of every CLI entry point, whether or not the command touches an LLM, and
inherited by :mod:`athenaeum.search` / :mod:`athenaeum.push_metrics` purely by
their living under this package root (issue athenaeum#1360). Because a submodule
import executes its package root first, that cost could not be escaped by
importing the submodule directly, nor by loading it via
``importlib.util.spec_from_file_location`` — measured and recorded in
``docs/measurements/retrieval-entry-point-measurements.md`` (issue athenaeum#1357).

The ``__all__`` contract is unchanged: every name in ``__all__`` still
resolves on the package, and ``from athenaeum import ingest`` still works.
``dir(athenaeum)`` is NOT unchanged (issue athenaeum#1402): it dropped from
78 names (v0.19.0) to 50 (0.20.0, `CHANGELOG.md`). The ~40 names lost were
never in ``__all__`` — they were submodule attributes (``athenaeum.config``,
``.pii``, ``.spend``, ``.storage``, ``.models``, ``.init``, …) that only
resolved because the old eager ``athenaeum.librarian`` import happened to
leave them as side-effect module attributes. ``import athenaeum;
athenaeum.config`` now raises ``AttributeError`` where it used to work;
``import athenaeum.config`` (or ``from athenaeum import config``) remains the
supported way to reach it — same as it already was for every module not
promoted into ``__all__``. Beyond ``__all__``, the only thing whose *timing*
merely moved (not its result) is the underlying module import for names in
``__all__`` itself — from import time to first attribute access.
``tests/test_import_budget.py``
pins the transitive import set so the chain cannot silently return; adding a
module-scope ``from athenaeum.librarian import run`` to this file, or to
:mod:`athenaeum.search`, fails it.

Layering: sits above L5 by necessity (it imports the CLI-adjacent
:mod:`athenaeum.librarian` pipeline entry points as well as the L1
:mod:`athenaeum.models` hub, L1 :mod:`athenaeum.init`, L1 file-store
contract types, and the L4 :mod:`athenaeum.bounce_join` reader trio) — this
file is the one place layering is deliberately collapsed, since a package
root must expose the whole stack's public surface in one namespace.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

# Issue athenaeum#1899 -- the one piece of behaviour this file carries, because
# it only works if it runs before anything imports onnxruntime, and every
# athenaeum submodule import executes this package root first. onnxruntime's
# 1DS telemetry client starts when the module loads; at interpreter shutdown
# its upload thread races the client's own teardown and SIGABRTs a process
# whose work already finished. `onnxruntime.disable_telemetry_events()` does
# not stop that client (measured: it still uploads), and the env var is read
# once, at load time, so setting it after the import is also a no-op.
# `setdefault` leaves an operator's explicit value alone.
os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
del os  # keep `dir(athenaeum)` to the advertised surface

if TYPE_CHECKING:
    # Re-stated for type checkers and IDEs only: these names resolve at runtime
    # through ``__getattr__`` below, but a static reader cannot follow that, and
    # mypy checks this block as if the imports were real.
    from athenaeum.bounce_join import (
        Deliverability,
        deliverability_for_page,
        join_identifier,
    )
    from athenaeum.init import init_knowledge_dir
    from athenaeum.librarian import (
        IngestResult,
        SessionEndResult,
        discover_raw_files,
        ingest,
        process_one,
        rebuild_index,
        reindex,
        run,
        session_end,
    )
    from athenaeum.models import (
        ClassifiedEntity,
        EntityAction,
        EntityIndex,
        EscalationItem,
        ProcessingResult,
        RawFile,
        WikiEntity,
        generate_uid,
        parse_frontmatter,
        render_frontmatter,
        slugify,
    )
    from athenaeum.storage import (
        FilesystemStore,
        ObjectMeta,
        Record,
        Store,
        StoreCapabilities,
        StoreConflictError,
        StoreKey,
        StoreKeyError,
        UnknownSurfaceError,
    )
    from athenaeum.storage import StoreLease as Lease
    from athenaeum.storage import StoreLeaseHeldError as LeaseHeldError

__all__ = [
    "ClassifiedEntity",
    "Deliverability",
    "EntityAction",
    "EntityIndex",
    "EscalationItem",
    "FilesystemStore",
    "IngestResult",
    "Lease",
    "LeaseHeldError",
    "ObjectMeta",
    "ProcessingResult",
    "RawFile",
    "Record",
    "SessionEndResult",
    "Store",
    "StoreCapabilities",
    "StoreConflictError",
    "StoreKey",
    "StoreKeyError",
    "UnknownSurfaceError",
    "WikiEntity",
    "deliverability_for_page",
    "discover_raw_files",
    "generate_uid",
    "ingest",
    "init_knowledge_dir",
    "join_identifier",
    "parse_frontmatter",
    "process_one",
    "rebuild_index",
    "reindex",
    "render_frontmatter",
    "run",
    "session_end",
    "slugify",
]

# Every public name, mapped to the module that defines it. Resolved on first
# attribute access and then cached into ``globals()``, so the second access is
# an ordinary dict lookup and the module is imported at most once.
_LAZY_EXPORTS: dict[str, str] = {
    # athenaeum.bounce_join
    "Deliverability": "athenaeum.bounce_join",
    "deliverability_for_page": "athenaeum.bounce_join",
    "join_identifier": "athenaeum.bounce_join",
    # athenaeum.init
    "init_knowledge_dir": "athenaeum.init",
    # athenaeum.librarian
    "IngestResult": "athenaeum.librarian",
    "SessionEndResult": "athenaeum.librarian",
    "discover_raw_files": "athenaeum.librarian",
    "ingest": "athenaeum.librarian",
    "process_one": "athenaeum.librarian",
    "rebuild_index": "athenaeum.librarian",
    "reindex": "athenaeum.librarian",
    "run": "athenaeum.librarian",
    "session_end": "athenaeum.librarian",
    # athenaeum.models
    "ClassifiedEntity": "athenaeum.models",
    "EntityAction": "athenaeum.models",
    "EntityIndex": "athenaeum.models",
    "EscalationItem": "athenaeum.models",
    "ProcessingResult": "athenaeum.models",
    "RawFile": "athenaeum.models",
    "WikiEntity": "athenaeum.models",
    "generate_uid": "athenaeum.models",
    "parse_frontmatter": "athenaeum.models",
    "render_frontmatter": "athenaeum.models",
    "slugify": "athenaeum.models",
}


#: The file store's contract types, served through the storage package. ``Lease`` and
#: ``LeaseHeldError`` are the file store's classes, which the package serves as
#: ``StoreLease`` and ``StoreLeaseHeldError``.
_STORAGE_EXPORTS: dict[str, str] = {
    "FilesystemStore": "FilesystemStore",
    "Lease": "StoreLease",
    "LeaseHeldError": "StoreLeaseHeldError",
    "ObjectMeta": "ObjectMeta",
    "Record": "Record",
    "Store": "Store",
    "StoreCapabilities": "StoreCapabilities",
    "StoreConflictError": "StoreConflictError",
    "StoreKey": "StoreKey",
    "StoreKeyError": "StoreKeyError",
    "UnknownSurfaceError": "UnknownSurfaceError",
}


def __getattr__(name: str) -> Any:
    """Resolve a public re-export on first access (PEP 562).

    ``__version__`` is included: reading it costs an ``importlib.metadata``
    import (~20 ms measured), which is real money against a per-invocation
    budget and is wasted on every command that never asks for the version.
    """
    if name == "__version__":
        from importlib.metadata import PackageNotFoundError
        from importlib.metadata import version as _pkg_version

        try:
            # Single-sourced from the installed distribution's metadata (issue
            # athenaeum#555, L12) -- hatchling populates this from
            # pyproject.toml's `version` at build time, so this constant and
            # pyproject.toml can never drift apart the way a hand-duplicated
            # literal here could (and once did: athenaeum#555).
            value: Any = _pkg_version("athenaeum")
        except PackageNotFoundError:
            # Editable/source checkout with no installed dist metadata (e.g.
            # running straight from a git clone without `pip install`). Not
            # expected in this repo's supported workflows (the dev extra always
            # installs the package), but fail soft rather than raising at
            # attribute-access time.
            value = "0.0.0+unknown"
        globals()["__version__"] = value
        return value

    if name in _STORAGE_EXPORTS:
        from athenaeum import storage

        value = getattr(storage, _STORAGE_EXPORTS[name])
        globals()[name] = value
        return value

    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    from importlib import import_module

    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Keep the package's advertised surface complete under lazy resolution.

    Without this, ``dir(athenaeum)`` would list only what has already been
    touched, so tab-completion and surface-extraction tooling
    (``tests/public_surface.py``) would see a surface that shrinks and grows
    depending on what ran first.
    """
    return sorted(set(globals()) | set(_LAZY_EXPORTS) | set(_STORAGE_EXPORTS) | {"__version__"})
