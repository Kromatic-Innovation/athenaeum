# SPDX-License-Identifier: Apache-2.0
"""Writer registry: names for agents and adapters that write facts (issue athenaeum#2041).

A writer-registry entry labels a writer; it does not verify one, and it never confers authority.

DEPRECATED (athenaeum#3286): this module is a re-export shim. The registry
evolved into the principals registry, ``principals.yaml``
(:mod:`athenaeum.access.principals`, reached through the :mod:`athenaeum.access`
facade), which reads a version-1 writer registry unchanged and upgrades it in
memory. New code should load principals; these names stay for existing callers
and keep their behaviour.

The path still resolves through :func:`athenaeum.config.resolve_writer_registry_path`
(env ``ATHENAEUM_WRITER_REGISTRY`` > yaml ``librarian.writer_registry_path`` >
``<knowledge_root>/writer-registry.yaml``).

Layering: L3 (access shim); imports only the :mod:`athenaeum.access` facade.
"""

from __future__ import annotations

from athenaeum.access import (
    LABELS_NOT_VERIFIES_SENTENCE,
    SUPPORTED_REGISTRY_VERSION,
    WriterEntry,
    WriterRegistry,
    WriterRegistryError,
    load_writer_registry,
    parse_writer_registry,
)

__all__ = [
    "LABELS_NOT_VERIFIES_SENTENCE",
    "SUPPORTED_REGISTRY_VERSION",
    "WriterEntry",
    "WriterRegistry",
    "WriterRegistryError",
    "load_writer_registry",
    "parse_writer_registry",
]
