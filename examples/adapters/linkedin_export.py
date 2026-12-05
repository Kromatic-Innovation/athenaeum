"""LinkedIn data-export -> raw-intake adapter (illustrative).

Reads the archive you get from LinkedIn's "Download your account data" and
writes one raw-intake file per connection (and, only when you pass
``--messages``, one per conversation). It follows the adapter contract in
``docs/extending/adapter-contract.md`` (Lane A, prose shape). It uses the Python
standard library only and imports nothing from ``athenaeum``. It needs no
sign-in, API key or network access: it reads a file you downloaded yourself.

Vendor format checked: 2026-12-05. The column names below come from LinkedIn's
published description of the data export, not from a live account:

* ``Connections.csv``: ``First Name``, ``Last Name``, ``URL``, ``Email Address``,
  ``Company``, ``Position``, ``Connected On``. The header row is preceded by a few
  lines of notes, which this adapter skips.
* ``messages.csv``: ``CONVERSATION ID``, ``CONVERSATION TITLE``, ``FROM``,
  ``SENDER PROFILE URL``, ``TO``, ``RECIPIENT PROFILE URLS``, ``DATE``,
  ``SUBJECT``, ``CONTENT``, ``FOLDER``.

Export formats change. If a column this adapter needs is missing it stops with a
message naming the column and writes nothing: every record is read and checked
before the first file is written.

Usage::

    python examples/adapters/linkedin_export.py <export dir or .zip> <knowledge dir>
    python examples/adapters/linkedin_export.py export.zip /tmp/kb --dry-run
    python examples/adapters/linkedin_export.py export.zip /tmp/kb --limit 20
    python examples/adapters/linkedin_export.py export.zip /tmp/kb --messages

Output goes to ``<knowledge dir>/raw/linkedin/<timestamp>-<uuid8>.md``. Check it
with ``athenaeum intake check --path <knowledge dir> <knowledge dir>/raw/linkedin``.

Behaviour worth knowing:

* Stdout carries counts only, never a name, address or message text.
* Provenance: ``source`` is the connection's profile address
  (``external:<url>``), or ``document:linkedin-export:...`` with a stable handle
  when a row has none. A conversation's ``source`` carries its conversation id.
  That ``source`` value is the record's stable handle.
* Re-runs: the contract lets a producer re-emit a record and leaves the merge to
  the compile run, but this example also keeps a small state file,
  ``raw/linkedin/.linkedin_export_state.json``, mapping a hash of each handle
  to a hash of the content last written. A record whose content is unchanged is
  not written again; a record whose content changed is written as a new file. The
  state file holds hashes only. Raw discovery reads only ``*.md`` and ``*.jsonl``
  files, so the state file is ignored by the engine. Delete it to re-emit
  everything.
* ``--limit N`` stops after the first ``N`` records in export order.
* ``Email Address`` is not read. The contract names no front-matter field for a
  contact's address, so the address is left out of the output.
* The adapter refuses an archive with a member path that would escape the archive
  root, and never writes outside ``<knowledge dir>/raw/linkedin``.

An export holds other people's personal information; see the README next to this
file before you store the output anywhere.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import secrets
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

SOURCE = "linkedin"
STATE_NAME = ".linkedin_export_state.json"
CONNECTION_COLUMNS = ("First Name", "Last Name", "URL", "Company", "Position", "Connected On")
MESSAGE_COLUMNS = ("CONVERSATION ID", "CONVERSATION TITLE", "FROM", "DATE", "CONTENT")
_MAX_MEMBER_BYTES = 256 * 1024 * 1024
_TIMESTAMP_FMT = "%Y%m%dT%H%M%SZ"


class ExportError(Exception):
    """A problem with the export itself; the message never carries record data."""


# --- archive access (directory or .zip) -----------------------------------------


class Archive:
    """Read-only view of an unpacked export directory or a ``.zip``."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._zip: zipfile.ZipFile | None = None
        if path.is_dir():
            self._root = path.resolve()
            self.names = sorted(
                p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_file()
            )
        elif path.is_file() and zipfile.is_zipfile(path):
            self._zip = zipfile.ZipFile(path)
            self.names = []
            for info in self._zip.infolist():
                _check_member_name(info.filename)
                if not info.is_dir():
                    self.names.append(info.filename)
        else:
            raise ExportError("export path is neither a directory nor a .zip file")

    def find(self, basename: str) -> str | None:
        """Member named *basename* at the archive root or one folder down."""
        wanted = basename.lower()
        for name in self.names:
            parts = PurePosixPath(name).parts
            if len(parts) <= 2 and parts[-1].lower() == wanted:
                return name
        return None

    def read(self, name: str) -> bytes:
        if self._zip is not None:
            info = self._zip.getinfo(name)
            if info.file_size > _MAX_MEMBER_BYTES:
                raise ExportError(f"{PurePosixPath(name).name}: file is too large")
            return self._zip.read(info)
        target = (self._root / name).resolve()
        if not target.is_relative_to(self._root):
            raise ExportError("refusing a path that escapes the export directory")
        if target.stat().st_size > _MAX_MEMBER_BYTES:
            raise ExportError(f"{PurePosixPath(name).name}: file is too large")
        return target.read_bytes()


def _check_member_name(name: str) -> None:
    """Refuse an archive member whose path could land outside the archive root."""
    posix = PurePosixPath(name.replace("\\", "/"))
    if posix.is_absolute() or ".." in posix.parts or (len(name) > 1 and name[1] == ":"):
        raise ExportError("refusing an archive with a path that escapes the archive root")


# --- parsing ---------------------------------------------------------------------


def _decode(raw: bytes, label: str) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ExportError(f"{label}: not valid UTF-8 text") from exc


def _rows_after_header(text: str, required: tuple[str, ...], label: str) -> list[dict[str, str]]:
    """Return the rows of a CSV whose header row may follow lines of notes."""
    lines = text.splitlines(keepends=True)
    header_at = None
    for i, line in enumerate(lines):
        cells = next(csv.reader([line]), [])
        if any(c.strip() in required for c in cells) and len(cells) > 1:
            header_at = i
            break
    if header_at is None:
        raise ExportError(f"{label}: no header row found; expected columns: {', '.join(required)}")
    csv.field_size_limit(sys.maxsize if sys.maxsize < 2**31 else 2**31 - 1)
    reader = csv.DictReader(io.StringIO("".join(lines[header_at:])))
    fields = [f.strip() for f in (reader.fieldnames or [])]
    reader.fieldnames = fields
    missing = [c for c in required if c not in fields]
    if missing:
        raise ExportError(f"{label}: missing column(s): {', '.join(missing)}")
    return [{k: (v or "").strip() for k, v in row.items() if k} for row in reader]


def _iso_date(value: str) -> str:
    """LinkedIn writes ``05 Jan 2025``; keep the value as given if it is not that."""
    for fmt in ("%d %b %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return value


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def build_connections(rows: list[dict[str, str]]) -> tuple[list[dict[str, str]], int]:
    """Turn ``Connections.csv`` rows into records; also return the empty-row count."""
    records: list[dict[str, str]] = []
    empty = 0
    for row in rows:
        name = f"{row['First Name']} {row['Last Name']}".strip()
        url = row["URL"]
        if not name and not url:
            empty += 1
            continue
        name = name or "LinkedIn connection"
        handle = (
            f"external:{url}"
            if url
            else f"document:linkedin-export:connection:{_digest(name, row['Connected On'])[:16]}"
        )
        facts = [
            ("Company", row["Company"]),
            ("Position", row["Position"]),
            ("Connected on", _iso_date(row["Connected On"])),
            ("LinkedIn profile", url),
        ]
        body = f"# {name}\n\nLinkedIn connection.\n\n" + "\n".join(
            f"- {label}: {value}" for label, value in facts if value
        )
        records.append(
            {
                "type": "person",
                "name": name,
                "description": "LinkedIn connection from a data export.",
                "source": handle,
                "body": body,
            }
        )
    return records, empty


def build_conversations(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    """Group ``messages.csv`` rows by conversation id, oldest message first."""
    grouped: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        if row["CONVERSATION ID"]:
            grouped.setdefault(row["CONVERSATION ID"], []).append(row)
    records = []
    for conv_id, msgs in grouped.items():
        msgs.sort(key=lambda m: m["DATE"])
        title = msgs[0]["CONVERSATION TITLE"] or "LinkedIn conversation"
        blocks = [f"# {title}\n"]
        for m in msgs:
            blocks.append(f"**{m['DATE']} - {m['FROM']}**\n\n{m['CONTENT']}\n")
        records.append(
            {
                "name": title,
                "description": "LinkedIn conversation from a data export.",
                "source": f"document:linkedin-export:conversation:{conv_id}",
                "body": "\n".join(blocks),
            }
        )
    return records


# --- writing ---------------------------------------------------------------------


def render_frontmatter(meta: dict[str, str]) -> str:
    """Hand-rendered front matter: a JSON string is a valid YAML double-quoted scalar."""
    lines = [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in meta.items()]
    return "---\n" + "\n".join(lines) + "\n---\n"


def render_record(record: dict[str, str]) -> str:
    meta = {k: record[k] for k in ("name", "description", "type", "source") if k in record}
    return render_frontmatter(meta) + "\n" + record["body"].rstrip() + "\n"


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def intake_dir(knowledge_dir: Path) -> Path:
    """``<knowledge dir>/raw/<source>``, guarded to stay inside ``raw/``."""
    if not knowledge_dir.is_dir():
        raise ExportError("knowledge directory does not exist")
    raw_root = (knowledge_dir / "raw").resolve()
    target = (raw_root / SOURCE).resolve()
    if not target.is_relative_to(raw_root) or raw_root.name != "raw":
        raise ExportError("refusing to write outside the raw/ intake tree")
    return target


def write_records(target: Path, records: list[dict[str, str]]) -> tuple[int, int]:
    """Write records not already in the state file; return ``(written, unchanged)``."""
    target.mkdir(parents=True, exist_ok=True)
    state_path = target / STATE_NAME
    state: dict[str, str] = {}
    if state_path.is_file():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))["records"]
        except (ValueError, KeyError, TypeError):
            state = {}
    written = unchanged = 0
    try:
        for record in records:
            text = render_record(record)
            handle_key, content_key = _digest(record["source"]), _digest(text)
            if state.get(handle_key) == content_key:
                unchanged += 1
                continue
            stamp = datetime.now(timezone.utc).strftime(_TIMESTAMP_FMT)
            _atomic_write(target / f"{stamp}-{secrets.token_hex(4)}.md", text)
            state[handle_key] = content_key
            written += 1
    finally:
        _atomic_write(state_path, json.dumps({"version": 1, "records": state}, indent=1) + "\n")
    return written, unchanged


# --- command line ----------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    archive = Archive(args.export)
    target = intake_dir(args.knowledge_dir)

    conn_name = archive.find("Connections.csv")
    if conn_name is None:
        raise ExportError("Connections.csv not found in the export")
    rows = _rows_after_header(
        _decode(archive.read(conn_name), "Connections.csv"), CONNECTION_COLUMNS, "Connections.csv"
    )
    connections, empty = build_connections(rows)

    conversations: list[dict[str, str]] = []
    messages_note = "off"
    if args.messages:
        msg_name = archive.find("messages.csv")
        if msg_name is None:
            messages_note = "messages.csv not found"
        else:
            msg_rows = _rows_after_header(
                _decode(archive.read(msg_name), "messages.csv"), MESSAGE_COLUMNS, "messages.csv"
            )
            conversations = build_conversations(msg_rows)
            messages_note = "on"

    records = connections + conversations
    if args.limit is not None:
        records = records[: args.limit]

    if args.dry_run:
        written, unchanged = 0, 0
    else:
        written, unchanged = write_records(target, records)
    print(
        f"linkedin_export: connections={len(connections)} "
        f"conversations={len(conversations)} skipped_empty_rows={empty} "
        f"selected={len(records)} written={written} unchanged={unchanged} "
        f"messages={messages_note} dry_run={'yes' if args.dry_run else 'no'}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write raw intake from a LinkedIn data export.")
    parser.add_argument("export", type=Path, help="Unpacked export directory or its .zip file.")
    parser.add_argument("knowledge_dir", type=Path, help="Knowledge directory (has raw/).")
    parser.add_argument("--dry-run", action="store_true", help="Print counts; write nothing.")
    parser.add_argument("--limit", type=int, metavar="N", help="Handle only the first N records.")
    parser.add_argument(
        "--messages", action="store_true", help="Also read messages.csv (off by default)."
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be zero or more")
    try:
        return run(args)
    except ExportError as exc:
        print(f"linkedin_export: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
