# SPDX-License-Identifier: Apache-2.0
"""Write the deployment's ``dimensions:`` declaration into ``athenaeum.yaml``.

:func:`write_dimensions_config` edits only the ``dimensions:`` block, after
:func:`athenaeum.dimensions.build_registry` has validated the new entries.

Layering: tier 6 (routines). Imports :mod:`athenaeum.config_core`,
:mod:`athenaeum.dimensions` and the storage layer.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from athenaeum.config_core import _find_top_level_block
from athenaeum.dimensions import build_registry
from athenaeum.storage import local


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
