"""Slack workspace-export -> raw-intake adapter (illustrative).

Reads the archive a workspace owner downloads from Slack's export tool and
writes one raw-intake file per channel per month. It follows the adapter contract
in ``docs/extending/adapter-contract.md`` (Lane A, prose shape). It uses the
Python standard library only and imports nothing from ``athenaeum``. It needs no
sign-in, API key or network access: it reads a file you downloaded yourself.

Vendor format checked: 2026-12-05. The key names below come from Slack's
published description of the workspace export, not from a live workspace:

* ``users.json``: a list of objects with ``id``, ``name``, ``real_name``,
  ``profile.display_name``, ``deleted``, ``is_bot``.
* ``channels.json``: a list of objects with ``id``, ``name``, ``created`` and more.
* ``<channel name>/YYYY-MM-DD.json``: a list of message objects with ``type``,
  ``subtype``, ``user``, ``text``, ``ts``.

Export formats change. If a key this adapter needs is missing it stops with a
message naming the key and writes nothing: every selected channel is read and
checked before the first file is written. Only ``channels.json`` channels are
read; private channels and direct messages live in other files of the export and
are not touched.

Usage::

    python examples/adapters/slack_export.py <export dir or .zip> <knowledge dir>
    python examples/adapters/slack_export.py export.zip /tmp/kb --channel general
    python examples/adapters/slack_export.py export.zip /tmp/kb --channel general --dry-run
    python examples/adapters/slack_export.py export.zip /tmp/kb --channel general --limit 3

With no ``--channel`` it lists each channel with its message count and writes
nothing. ``--channel`` may be repeated. Output goes to
``<knowledge dir>/raw/slack/<timestamp>-<uuid8>.md``. Check it with
``athenaeum intake check --path <knowledge dir> <knowledge dir>/raw/slack``.

Behaviour worth knowing:

* Stdout carries counts only: never a person's name or message text. The channel
  listing prints channel names, because that is how you pick one.
* User ids (also ``<@U123>`` mentions inside text) become display names, taken from
  ``profile.display_name``, else ``real_name``, else ``name``.
* Dropped: messages with a ``*_join`` or ``*_leave`` subtype, a ``bot_*`` subtype,
  and messages from a user ``users.json`` marks ``is_bot``. The counts shown count
  the messages that are kept.
* Provenance: ``source`` is ``document:slack-export:<channel id>:<YYYY-MM>``,
  which is also the record's stable handle.
* Re-runs: the contract lets a producer re-emit a record and leaves the merge to
  the compile run, but this example also keeps a small state file,
  ``raw/slack/.slack_export_state.json``, mapping a hash of each handle to a hash
  of the content last written. A channel-month whose content is unchanged is not
  written again; one whose content changed is written as a new file. The state
  file holds hashes only. Raw discovery reads only ``*.md`` and ``*.jsonl`` files,
  so the engine ignores it. Delete it to re-emit everything.
* ``--limit N`` stops after the first ``N`` channel-months.
* The adapter refuses an archive with a member path that would escape the archive
  root, and never writes outside ``<knowledge dir>/raw/slack``.

An export holds other people's personal information; see the README next to this
file before you store the output anywhere.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

SOURCE = "slack"
STATE_NAME = ".slack_export_state.json"
_DAY_FILE = re.compile(r"^(\d{4}-\d{2})-\d{2}\.json$")
_MENTION = re.compile(r"<@([A-Z0-9]+)>")
_MAX_MEMBER_BYTES = 256 * 1024 * 1024
_TIMESTAMP_FMT = "%Y%m%dT%H%M%SZ"


class ExportError(Exception):
    """A problem with the export itself; the message never carries message text."""


# --- archive access (directory or .zip) -----------------------------------------


class Archive:
    """Read-only view of an unpacked export directory or a ``.zip``."""

    def __init__(self, path: Path) -> None:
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
        self.prefix = self._find_prefix()

    def _find_prefix(self) -> str:
        """Folder holding ``users.json``: the archive root or one folder down."""
        for name in self.names:
            parts = PurePosixPath(name).parts
            if len(parts) <= 2 and parts[-1] == "users.json":
                return "/".join(parts[:-1])
        return ""

    def has(self, rel: str) -> bool:
        return self._full(rel) in self.names

    def _full(self, rel: str) -> str:
        return f"{self.prefix}/{rel}" if self.prefix else rel

    def listing(self, folder: str) -> list[str]:
        """File names (not paths) directly inside *folder* of the export."""
        base = PurePosixPath(self._full(folder))
        return sorted(PurePosixPath(n).name for n in self.names if PurePosixPath(n).parent == base)

    def read(self, rel: str) -> bytes:
        name = self._full(rel)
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


def _load_json_list(archive: Archive, rel: str) -> list[Any]:
    if not archive.has(rel):
        raise ExportError(f"{rel} not found in the export")
    try:
        data = json.loads(archive.read(rel).decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ExportError(f"{rel}: not valid JSON") from exc
    if not isinstance(data, list):
        raise ExportError(f"{rel}: expected a JSON list")
    return data


def _require(items: list[Any], keys: tuple[str, ...], label: str) -> None:
    """Fail naming the first key a list's objects lack (never the values)."""
    for item in items:
        if not isinstance(item, dict):
            raise ExportError(f"{label}: expected a list of objects")
        for key in keys:
            if key not in item:
                raise ExportError(f"{label}: missing key: {key}")


class Users:
    def __init__(self, users: list[Any]) -> None:
        self._names: dict[str, str] = {}
        self.bots: set[str] = set()
        for u in users:
            profile = u.get("profile") if isinstance(u.get("profile"), dict) else {}
            self._names[u["id"]] = (
                profile.get("display_name") or u.get("real_name") or u["name"] or u["id"]
            )
            if u.get("is_bot"):
                self.bots.add(u["id"])

    def name(self, user_id: str) -> str:
        return self._names.get(user_id, "unknown user")

    def resolve_mentions(self, text: str) -> str:
        return _MENTION.sub(lambda m: "@" + self.name(m.group(1)), text)


def _is_dropped(message: dict[str, Any], users: Users) -> bool:
    subtype = str(message.get("subtype") or "")
    if subtype.endswith("_join") or subtype.endswith("_leave") or subtype.startswith("bot_"):
        return True
    return message.get("user") in users.bots


def _parse_ts(value: Any, label: str) -> float:
    """A message ``ts`` as seconds since the epoch, or an ExportError naming the key."""
    try:
        ts = float(value)
        if not math.isfinite(ts):
            raise ValueError("not finite")
        datetime.fromtimestamp(ts, timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise ExportError(f"{label}: key 'ts' is not a valid timestamp") from exc
    return ts


def channel_months(
    archive: Archive, channel: dict[str, Any], users: Users
) -> dict[str, list[tuple[float, str, str]]]:
    """Kept messages of one channel, grouped by month: ``(ts, author, text)``."""
    months: dict[str, list[tuple[float, str, str]]] = {}
    label = "channel day file"
    for fname in archive.listing(channel["name"]):
        match = _DAY_FILE.match(fname)
        if not match:
            continue
        rel = f"{channel['name']}/{fname}"
        try:
            day = json.loads(archive.read(rel).decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ExportError(f"{label}: not valid JSON") from exc
        if not isinstance(day, list):
            raise ExportError(f"{label}: expected a JSON list")
        _require(day, ("ts",), label)
        for message in day:
            if _is_dropped(message, users):
                continue
            _require([message], ("text",), label)
            months.setdefault(match.group(1), []).append(
                (
                    _parse_ts(message["ts"], label),
                    users.name(message.get("user", "")),
                    users.resolve_mentions(str(message["text"])),
                )
            )
    return months


def build_records(
    channel: dict[str, Any], months: dict[str, list[tuple[float, str, str]]]
) -> list[dict[str, str]]:
    records = []
    for month in sorted(months):
        lines = []
        for ts, author, text in sorted(months[month]):
            when = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            first, *rest = text.splitlines() or [""]
            lines.append(f"- [{when}] {author}: {first}" + "".join(f"\n  {r}" for r in rest))
        records.append(
            {
                "name": f"slack-{channel['name']}-{month}",
                "description": f"Slack channel messages for {month}, from a workspace export.",
                "source": f"document:slack-export:{channel['id']}:{month}",
                "body": f"# #{channel['name']} - {month}\n\n" + "\n".join(lines),
            }
        )
    return records


# --- writing ---------------------------------------------------------------------


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def render_frontmatter(meta: dict[str, str]) -> str:
    """Hand-rendered front matter: a JSON string is a valid YAML double-quoted scalar."""
    lines = [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in meta.items()]
    return "---\n" + "\n".join(lines) + "\n---\n"


def render_record(record: dict[str, str]) -> str:
    meta = {k: record[k] for k in ("name", "description", "source")}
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

    users_raw = _load_json_list(archive, "users.json")
    _require(users_raw, ("id", "name"), "users.json")
    channels = _load_json_list(archive, "channels.json")
    _require(channels, ("id", "name"), "channels.json")
    users = Users(users_raw)

    if not args.channel:
        for channel in channels:
            count = sum(len(v) for v in channel_months(archive, channel, users).values())
            print(f"channel {channel['name']}: {count} messages")
        print(f"slack_export: channels={len(channels)} written=0 (pass --channel to import)")
        return 0

    by_name = {c["name"]: c for c in channels}
    unknown = [n for n in args.channel if n not in by_name]
    if unknown:
        raise ExportError(f"channel not in channels.json: {', '.join(unknown)}")

    records: list[dict[str, str]] = []
    kept = 0
    for name in dict.fromkeys(args.channel):
        months = channel_months(archive, by_name[name], users)
        kept += sum(len(v) for v in months.values())
        records += build_records(by_name[name], months)
    total = len(records)
    if args.limit is not None:
        records = records[: args.limit]

    if args.dry_run:
        written, unchanged = 0, 0
    else:
        written, unchanged = write_records(target, records)
    print(
        f"slack_export: channels={len(set(args.channel))} messages_kept={kept} "
        f"channel_months={total} selected={len(records)} written={written} "
        f"unchanged={unchanged} dry_run={'yes' if args.dry_run else 'no'}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write raw intake from a Slack workspace export.")
    parser.add_argument("export", type=Path, help="Unpacked export directory or its .zip file.")
    parser.add_argument("knowledge_dir", type=Path, help="Knowledge directory (has raw/).")
    parser.add_argument(
        "--channel",
        action="append",
        default=[],
        metavar="NAME",
        help="Channel to import; repeatable. With none, list channels and write nothing.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print counts; write nothing.")
    parser.add_argument("--limit", type=int, metavar="N", help="Handle only the first N records.")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be zero or more")
    try:
        return run(args)
    except ExportError as exc:
        print(f"slack_export: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
