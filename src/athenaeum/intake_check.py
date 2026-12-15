# SPDX-License-Identifier: Apache-2.0
"""``athenaeum intake check`` — would the engine recognise these raw files? (athenaeum#3315)

A producer that writes into ``raw/<source>/`` learns today that a file was not
what the engine expected only from what a compile run does with it. This module
answers the question ahead of time, read-only: for each file, what the compile
run will treat it as, and which of its page types and fields this deployment
does not know.

It states no recognition rule of its own. The shape verdict comes from
:func:`athenaeum.intake._is_claimed_correction_batch` (the function raw discovery
uses to claim a batch), the filename check from :data:`athenaeum.intake.RAW_FILE_RE`,
the batch header from :func:`athenaeum.corrections.parse_batch_envelope`, the
record rules from :data:`athenaeum.corrections.ALLOWED_RECORD_KEYS` and
:data:`athenaeum.corrections.CORRECTION_OPS`, and the vocabulary from
:func:`athenaeum.config.resolve_corrections_fields` and the deployment's
``types.md``. Whether a file declares a version this build does not accept comes from
:func:`athenaeum.intake.unsupported_format_key`, the rule discovery applies.

Values from a checked file are never put in a finding: a finding carries a
stable code, a severity, the file path, an optional record ordinal and the NAME
of the key concerned.

Takes no lock, makes no model call and writes nothing.

Layering: L7 (orchestration). Imports :mod:`athenaeum.intake` and
:mod:`athenaeum.corrections` (both L6); nothing imports this module except
``_cmd_intake``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.config import resolve_corrections_fields
from athenaeum.corrections import (
    ALLOWED_RECORD_KEYS,
    KNOWN_SCHEMA_VERSIONS,
    _read_text,
    _universal_lines,
    field_definition_problem,
    hoist_record,
    parse_batch_envelope,
    record_shape_problems,
)
from athenaeum.intake import (
    PROSE_FORMAT_VERSIONS,
    RAW_FILE_RE,
    _is_claimed_correction_batch,
    _read_first_line,
    unsupported_format_key,
)
from athenaeum.models import parse_frontmatter
from athenaeum.schemas import KNOWN_TYPES
from athenaeum.storage import content_reader_for, load_schema_list, local

SHAPE_PROSE = "prose"
SHAPE_CORRECTIONS_BATCH = "corrections-batch"
SHAPE_NOT_SEEN = "not-seen"
#: A file declaring a format version this build does not accept (athenaeum#3316):
#: discovery leaves it in place and compiles nothing from it.
SHAPE_UNSUPPORTED_VERSION = "unsupported-version"

SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"
SEVERITY_NOTE = "note"

#: Extensions raw discovery picks up. Mirrors the globs in
#: ``athenaeum.intake._discover_raw_files_in_dir``.
_SEEN_SUFFIXES = (".md", ".jsonl")

_IGNORED_NAMES = frozenset({".gitkeep", ".DS_Store"})

_READ_FAILURES = (OSError, UnicodeDecodeError, local.LocalRefusal, storage.BackendKeyError)


class IntakeCheckError(Exception):
    """The check could not run (no knowledge directory, unreadable configuration or path)."""


def contract() -> dict[str, list[int]]:
    """Accepted intake-format versions per shape, read from the engine's constants
    (:data:`athenaeum.intake.PROSE_FORMAT_VERSIONS`,
    :data:`athenaeum.corrections.KNOWN_SCHEMA_VERSIONS`)."""
    return {
        "prose": list(PROSE_FORMAT_VERSIONS),
        "corrections": sorted(KNOWN_SCHEMA_VERSIONS),
    }


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    path: str
    message: str
    record: int | None = None
    key: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "path": self.path,
            "message": self.message,
            "record": self.record,
            "key": self.key,
        }


@dataclass
class FileReport:
    path: str
    shape: str
    shape_reason: str
    findings: list[Finding] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "shape": self.shape,
            "shape_reason": self.shape_reason,
            "findings": [f.as_dict() for f in self.findings],
        }


@dataclass
class CheckReport:
    files: list[FileReport]

    def findings(self) -> Iterable[Finding]:
        for f in self.files:
            yield from f.findings

    def summary(self) -> dict[str, int]:
        found = list(self.findings())
        return {
            "files": len(self.files),
            "errors": sum(1 for f in found if f.severity == SEVERITY_ERROR),
            "warnings": sum(1 for f in found if f.severity == SEVERITY_WARNING),
            "notes": sum(1 for f in found if f.severity == SEVERITY_NOTE),
        }

    def exit_code(self) -> int:
        return 1 if self.summary()["errors"] else 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "files": [f.as_dict() for f in self.files],
            "summary": self.summary(),
            "contract": contract(),
        }


@dataclass(frozen=True)
class Vocabulary:
    """What this deployment declares: page types and the corrections allowlist."""

    types: frozenset[str]
    fields: dict[str, dict[str, Any]]


def load_vocabulary(
    store: storage.StoreArg | None,
    config: dict[str, Any],
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> Vocabulary:
    """The deployment's declared page types and corrections allowlist, read the way
    the compile run reads them (``types.md`` falling back to ``KNOWN_TYPES``)."""
    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    knowledge_path = storage.legacy_path(res, "knowledge_root")
    declared = load_schema_list(
        content_reader_for(knowledge_path, config),
        knowledge_path / "wiki" / "_schema",
        "types.md",
    )
    return Vocabulary(
        types=frozenset(declared or KNOWN_TYPES),
        fields=resolve_corrections_fields(config),
    )


def expand_paths(paths: Iterable[Path]) -> list[Path]:
    """The files named by *paths*: a file as given, a directory as the files raw
    discovery would look at in it (its own files and those one level below)."""
    out: list[Path] = []
    for given in paths:
        probe = local.probe(given)
        if probe.is_dir:
            out.extend(_files_in(given, descend=True))
        elif probe.exists:
            out.append(given)
        else:
            raise IntakeCheckError("no such file or directory among the given paths")
    return out


def _files_in(directory: Path, *, descend: bool) -> list[Path]:
    view = storage.dir_view(directory)
    names = sorted({m.key.name for m in view.files.list(recursive=False)})
    found = [directory / n for n in names if n not in _IGNORED_NAMES]
    if descend:
        for sub in sorted(view.files.dirs()):
            found.extend(_files_in(directory / sub, descend=False))
    return found


def _shape(path: Path) -> tuple[str, str]:
    if path.suffix.lower() not in _SEEN_SUFFIXES:
        return SHAPE_NOT_SEEN, "raw discovery only picks up .md and .jsonl files"
    if path.suffix.lower() == ".jsonl" and _is_claimed_correction_batch(path):
        return SHAPE_CORRECTIONS_BATCH, "first line is a valid batch header"
    declared = unsupported_format_key(path)
    if declared is not None:
        return SHAPE_UNSUPPORTED_VERSION, (
            f"`{declared}` declares a version this build does not accept, so the "
            "compile run sets the file aside: left in place, not compiled"
        )
    return SHAPE_PROSE, "ordinary intake"


def _failed_header_code(first_line: str | None) -> str | None:
    """The finding code when *first_line* is meant as a batch header but was refused,
    else ``None`` (a ``.jsonl`` whose first line is not a batch header is just prose).
    A refused ``schema_version`` never gets here: the file is set aside first."""
    if first_line is None:
        return None
    try:
        obj = json.loads(first_line)
    except ValueError:
        return None
    if not isinstance(obj, dict) or obj.get("record") != "batch":
        return None
    return "batch-header-invalid"


def check_file(path: Path, vocab: Vocabulary) -> FileReport:
    shape, why = _shape(path)
    name = str(path)
    report = FileReport(path=name, shape=shape, shape_reason=why)

    def add(code: str, severity: str, message: str, **kw: Any) -> None:
        report.findings.append(Finding(code, severity, name, message, **kw))

    if shape == SHAPE_NOT_SEEN:
        return report
    if shape == SHAPE_UNSUPPORTED_VERSION:
        add(
            "unsupported-version",
            SEVERITY_ERROR,
            why,
            key=unsupported_format_key(path),
        )
        return report
    try:
        text = _read_text(path)
    except (*_READ_FAILURES, FileNotFoundError):
        add("file-unreadable", SEVERITY_ERROR, "the file could not be read as UTF-8 text")
        return report

    if shape == SHAPE_CORRECTIONS_BATCH:
        _check_batch(text, vocab, add)
        return report

    if RAW_FILE_RE.match(path.name) is None:
        add(
            "filename-nonconforming",
            SEVERITY_WARNING,
            "name does not match the raw filename pattern; the file is still "
            "compiled, without a timestamp",
        )
    if path.suffix.lower() == ".jsonl":
        try:
            first_line = _read_first_line(path)
        except _READ_FAILURES:
            first_line = None
        code = _failed_header_code(first_line)
        if code is not None:
            report.shape_reason = (
                "first line is meant as a batch header but is not a valid one, so the "
                "compile run treats the file as prose"
            )
            add(code, SEVERITY_ERROR, report.shape_reason)
        return report
    _check_prose(text, vocab, add)
    return report


def _check_prose(text: str, vocab: Vocabulary, add: Any) -> None:
    meta, _body = parse_frontmatter(text)
    if not isinstance(meta, dict):
        meta = {}
    if not meta and text.lstrip().startswith("---"):
        add(
            "prose-frontmatter-unparseable",
            SEVERITY_WARNING,
            "frontmatter block does not parse; the file is compiled without its metadata",
        )
    if not meta.get("source"):
        add(
            "prose-source-missing",
            SEVERITY_WARNING,
            "no `source` in frontmatter; the file is compiled without provenance",
            key="source",
        )
    page_type = meta.get("type")
    if isinstance(page_type, str) and page_type not in vocab.types:
        add(
            "type-undeclared",
            SEVERITY_WARNING,
            "`type` is not a page type this deployment declares",
            key="type",
        )


_RECORD_PROBLEM_FINDINGS: tuple[tuple[str, str, str, str], ...] = (
    ("op", "record-op-invalid", "op", "`op` is missing or not one of the known operations"),
    ("field", "record-field-invalid", "field", "`field` is missing or is not a non-empty string"),
    (
        "value",
        "record-missing-value",
        "value",
        "`value` is missing, so the record is raised to a higher tier",
    ),
    (
        "observed-at",
        "record-observed-at-invalid",
        "observed_at",
        "`observed_at` is missing or empty, so the record is raised to a higher tier",
    ),
    (
        "source-missing",
        "record-source-missing",
        "source",
        "`source` is missing, so the record is raised to a higher tier",
    ),
    (
        "source-unparseable",
        "record-source-invalid",
        "source",
        "`source` cannot be parsed, so the record is raised to a higher tier",
    ),
)

_FIELD_PROBLEM_FINDINGS: dict[str, tuple[str, str, str]] = {
    "field-not-allowlisted": (
        "field-not-allowlisted",
        "`field` is not on this deployment's corrections allowlist, so the "
        "record is raised to a higher tier instead of applied",
        "field",
    ),
    "writer": (
        "field-writer-not-permitted",
        "the batch submitter is not a permitted writer for `field`, so the "
        "record is raised to a higher tier",
        "submitter",
    ),
    "op-shape": (
        "record-op-shape-mismatch",
        "`op` is not valid for the shape this deployment declares for `field`",
        "op",
    ),
    "shape": (
        "field-shape-unrecognized",
        "the deployment declares a shape for `field` the engine does not know",
        "field",
    ),
}


def _check_batch(text: str, vocab: Vocabulary, add: Any) -> None:
    lines = _universal_lines(text)
    envelope = parse_batch_envelope(lines[0]) or {}
    defaults = envelope.get("defaults")
    if not isinstance(defaults, dict):
        defaults = {}
    records = [ln for ln in lines[1:] if ln.strip()]
    for ordinal, line in enumerate(records):
        try:
            rec = json.loads(line)
        except ValueError:
            rec = None
        if not isinstance(rec, dict):
            add(
                "record-not-an-object",
                SEVERITY_ERROR,
                "line is not a JSON object",
                record=ordinal,
            )
            continue
        effective = hoist_record(rec, defaults)
        problems = dict(record_shape_problems(rec, effective))
        if "record-kind" in problems:
            add(
                "record-kind-invalid",
                SEVERITY_ERROR,
                "`record` is not \"correction\"",
                record=ordinal,
                key="record",
            )
        for key in sorted(set(rec) - ALLOWED_RECORD_KEYS):
            add(
                "record-unknown-key",
                SEVERITY_ERROR,
                "record carries a key the engine does not know",
                record=ordinal,
                key=str(key),
            )
        target = effective.get("target")
        if "target" in problems:
            add(
                "record-target-invalid",
                SEVERITY_ERROR,
                "`target` is missing or is not a non-empty object",
                record=ordinal,
                key="target",
            )
        elif isinstance(target, dict) and isinstance(target.get("type"), str):
            if target["type"] not in vocab.types:
                add(
                    "type-undeclared",
                    SEVERITY_WARNING,
                    "target `type` is not a page type this deployment declares",
                    record=ordinal,
                    key="type",
                )
        for problem, code, key, message in _RECORD_PROBLEM_FINDINGS:
            if problem in problems:
                add(code, SEVERITY_ERROR, message, record=ordinal, key=key)
        if "field" not in problems:
            field_problem = field_definition_problem(
                effective.get("field"),
                effective.get("op"),
                envelope.get("submitter"),
                vocab.fields,
            )
            if field_problem is not None:
                code, message, key = _FIELD_PROBLEM_FINDINGS[field_problem[0]]
                add(code, SEVERITY_ERROR, message, record=ordinal, key=key)
        if "correction_id" in rec:
            add(
                "correction-id-ignored",
                SEVERITY_NOTE,
                "the engine computes the correction id itself and ignores the supplied one",
                record=ordinal,
                key="correction_id",
            )


def check_paths(
    paths: Iterable[Path],
    store: storage.StoreArg | None,
    config: dict[str, Any],
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> CheckReport:
    """Check every file named by *paths* against the deployment at *store*."""
    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    vocab = load_vocabulary(storage.legacy_path(res, "knowledge_root"), config)
    return CheckReport(files=[check_file(p, vocab) for p in expand_paths(paths)])


def format_text(report: CheckReport) -> str:
    lines: list[str] = []
    for f in report.files:
        lines.append(f"{f.path}: {f.shape} ({f.shape_reason})")
        for fd in f.findings:
            where = f" record {fd.record}" if fd.record is not None else ""
            lines.append(f"  {fd.severity} {fd.code}{where}: {fd.message}")
    s = report.summary()
    lines.append(
        f"{s['files']} file(s): {s['errors']} error(s), {s['warnings']} warning(s), "
        f"{s['notes']} note(s)"
    )
    return "\n".join(lines)
