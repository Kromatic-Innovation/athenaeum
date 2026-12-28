# SPDX-License-Identifier: Apache-2.0
"""Shared idempotent-append helper for ``docs/measurements/memory-model-measurements.md``.

Issue athenaeum#713 (v6 MVP (c), the measurement pack) needs the SAME idempotent-
append shape :func:`athenaeum.push_metrics.write_snapshot` already established
for that file (issue athenaeum#711): file absent -> write the shared header plus one
new section; section absent -> append the section at EOF; section present ->
insert just the new dated sub-entry right after the existing heading line so
repeated runs accumulate entries in run order and NEVER overwrite an earlier
one. Three new artifact modules (shadow-linkage, backlog price sheet,
ordinary-night table) all need this exact behaviour against different
section headings in the SAME file, so it is factored here once rather than
copied three times — the same "one place, not N" discipline
:mod:`athenaeum.clusters` documents for its own C1-C4 formation routine and
:mod:`athenaeum.wiki_dedupe` echoes for issue athenaeum#803.

``push_metrics.write_snapshot`` is intentionally left as-is (it predates this
module and is already shipped/tested) — this is not a refactor of that
function, just the shared primitive its three new siblings build on.

**Reading pinned by issue athenaeum#1095 (AC6):** "replaces" in the AC's
"replaces its own section, not the whole document" means each generator
replaces/updates only its OWN ``##`` section — it ACCUMULATES dated
sub-entries within that section and never overwrites an earlier one, and it
never touches a sibling ``##`` section's heading or entries. A destructive
whole-document or whole-section overwrite would discard measurement history,
which the AC's own document-scope-vs-section-scope framing rules out.

Layering: tier 4, records. It writes dated entries into a stored log, as
:mod:`athenaeum.run_summary_log` does. Reaches the file only through :mod:`athenaeum.storage`.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from athenaeum import storage
from athenaeum.storage import ConflictError, local

#: Re-plan attempts for a read-modify-write that loses a race (re-read, re-apply, retry).
REWRITE_ATTEMPTS = 5


def code_revision() -> str:
    """The revision stamp a measurement report records for the running code.

    The installed package's version, from its metadata (``"unknown"`` when the package is
    not installed): no ``git`` process, and no working tree to look at. The reports still
    label it ``git_sha``, so every consumer keeps reading the same key. Never raises.
    """
    import importlib.metadata

    try:
        return importlib.metadata.version("athenaeum") or "unknown"
    except importlib.metadata.PackageNotFoundError:
        return "unknown"
    except Exception:  # noqa: BLE001 — best-effort, never break the measurement run
        return "unknown"


def get_version() -> str:
    """The running process's ``athenaeum.__version__`` (athenaeum#3385: the one
    definition behind each measurement module's ``_get_version``)."""
    from athenaeum import __version__

    return __version__


def get_git_sha(repo_root: Path | None = None) -> str:
    """The revision stamp for a report's ``git_sha`` line (*repo_root* is no longer
    used; kept so every existing call site keeps its argument)."""
    return code_revision()


def rewrite_text(path: Path, plan: Callable[[str | None], str]) -> None:
    """Read the file at *path*, apply *plan* to its text (``None`` when absent), write it back.

    The write is compare-and-swap: a create-only put when the file was absent, otherwise
    a put at the version read. A concurrent writer between the read and the put fails the
    put; the file is then re-read and *plan* re-applied to the fresh text, up to
    :data:`REWRITE_ATTEMPTS` times, after which :class:`~athenaeum.storage.ConflictError`
    is raised. A new file is ``0600``; an existing file keeps its mode.
    """
    path = Path(path)
    name = path.name
    files = storage.dir_view(path.parent).files
    target = local.export(path)
    in_store = local.in_store_location(path.parent)
    for _ in range(REWRITE_ATTEMPTS):
        meta = files.meta(name)
        raw = None if meta is None else files.read(name)
        if meta is not None and raw is None:
            continue  # removed between the metadata and the read: look again
        existing = None if raw is None else raw.decode("utf-8")
        data = plan(existing).encode("utf-8")
        try:
            if in_store:
                files.put(name, data, expect=None if meta is None else meta.version)
            elif raw is None:
                # Outside every store: the storage layer's off-store writer, at the
                # version of the bytes just read.
                target.create_only(data, private=True)
            else:
                target.swap(data, expect=target.version_of(raw))
        except (local.VersionConflict, ConflictError):
            continue
        return
    raise ConflictError(f"{path}: still changing after {REWRITE_ATTEMPTS} attempts")

#: Identical preamble to ``push_metrics._SNAPSHOT_HEADER`` — this IS the file
#: header, not a per-artifact one, so every writer that creates the file from
#: scratch must render the same text regardless of which artifact ran first.
DOCS_HEADER = """# Memory model measurements

Durable home for v6 (dimensional memory model) measurement artifacts.
Each `##` section is produced by one epic child issue and states, inline,
the reproducible command that generated it. This file is committed, and
the commands that write here never edit any other document.
"""


def append_measurement_section(
    docs_path: Path,
    *,
    section_heading: str,
    entry_markdown: str,
) -> Path:
    """Idempotently write/append one dated *entry_markdown* under *section_heading*.

    Args:
        docs_path: ``docs/measurements/memory-model-measurements.md`` (or a test-owned
            stand-in).
        section_heading: e.g. ``"## Shadow-mode complete-linkage population"``
            — matched as a literal substring, exactly as
            ``push_metrics.write_snapshot`` matches its own heading.
        entry_markdown: the dated sub-entry body (starting with ``### Snapshot
            ...`` or equivalent) — WITHOUT the ``##`` section heading line.

    Behaviour:

    - File absent: write :data:`DOCS_HEADER` + *section_heading* + *entry_markdown*.
    - File present, *section_heading* absent: append *section_heading* +
      *entry_markdown* at EOF.
    - File present, *section_heading* present: insert *entry_markdown*
      immediately after the heading line, so entries accumulate in run
      order and an earlier entry is never touched or reordered.

    Uses :func:`athenaeum.storage.filestore.atomic_write_text` for the whole-file
    replace, so a crash mid-write can never leave a torn file.
    """
    entry = entry_markdown.strip("\n")

    def plan(existing: str | None) -> str:
        if existing is None:
            return DOCS_HEADER + "\n" + section_heading + "\n\n" + entry + "\n"
        if section_heading not in existing:
            sep = "" if existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
            return existing + sep + section_heading + "\n\n" + entry + "\n"
        heading_idx = existing.index(section_heading)
        insert_at = heading_idx + len(section_heading)
        return existing[:insert_at] + "\n\n" + entry + "\n" + existing[insert_at:]

    rewrite_text(docs_path, plan)
    return docs_path
