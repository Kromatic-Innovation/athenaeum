# SPDX-License-Identifier: Apache-2.0
"""What a corrections batch header is, and which format versions this build accepts.

The single definition of a valid envelope (`docs/design/field-corrections.md` §3.1),
kept apart from :mod:`athenaeum.corrections`, which applies the batch, so that
discovery, the intake checker and the raise-message codec can read a header without
loading the applier (athenaeum#3329).

Pure: no file access, standard library only.
"""

from __future__ import annotations

import json
from typing import Any

#: `schema_version` values this build accepts: the corrections-batch counterpart of
#: :data:`athenaeum.intake.PROSE_FORMAT_VERSIONS`. The current version is 1 and there is
#: no previous one. A batch declaring any other value is deliberately NOT a valid
#: envelope (`docs/design/field-corrections.md` §3.1 condition 3), and (athenaeum#3316)
#: discovery sets the file aside — left in place, never compiled, reported as
#: `unsupported_format` in the run summary — instead of compiling it as prose on a guess.
KNOWN_SCHEMA_VERSIONS: frozenset[int] = frozenset({1})


def parse_batch_envelope(first_line: str) -> dict[str, Any] | None:
    """Parse a `.jsonl` file's first line as a correction-batch envelope.

    Returns the parsed envelope dict when ALL of
    `docs/design/field-corrections.md` §3.1's conditions hold:

    1. It parses as JSON.
    2. ``record == "batch"``.
    3. ``schema_version`` is present and is a version this build knows how
       to process (:data:`KNOWN_SCHEMA_VERSIONS`).
    4. ``batch_id`` and ``created_at`` are present (non-empty).

    Returns ``None`` otherwise — deliberately not an exception. This is THE
    single definition of "valid envelope," used by both
    `intake.discover_raw_files`'s skip (so a conformant batch is claimed by
    the correction phase instead of being double-processed as prose) and by
    the correction phase itself. A line that fails this check is ordinary
    raw intake — nothing here rejects a batch or a file; only discovery's
    caller decides where a non-envelope line ends up (ordinary intake,
    unchanged).
    """
    try:
        obj = json.loads(first_line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    if obj.get("record") != "batch":
        return None
    schema_version = obj.get("schema_version")
    # bool is an int subclass; exclude it explicitly (matches the
    # bool-is-an-int-subclass guard convention in athenaeum.config).
    if not isinstance(schema_version, int) or isinstance(schema_version, bool):
        return None
    if schema_version not in KNOWN_SCHEMA_VERSIONS:
        return None
    if not obj.get("batch_id") or not obj.get("created_at"):
        return None
    return obj
