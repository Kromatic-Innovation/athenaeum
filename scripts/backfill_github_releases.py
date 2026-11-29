#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Backfill GitHub Releases for ``v*`` tags that have none (athenaeum#3363).

``release.yml``'s ``github-release`` job creates a Release on every new tag.
Tags cut before that job existed have none. This script finds them and creates
the missing Releases. It is re-runnable: a tag that already has a Release is
skipped, so a second run creates nothing.

Dry-run by default. Nothing is created unless ``--apply`` is given:

    python scripts/backfill_github_releases.py            # print the plan
    python scripts/backfill_github_releases.py --apply    # create the releases

Each body is built like ``release.yml`` builds one, with
``scripts/extract_release_notes.py`` and the same 60,000-character guard:

1. the version's section in ``CHANGELOG.md``; else
2. the version's section in ``CHANGELOG-archive.md`` (older sections live
   there); else
3. the annotated tag's message, truncated to the same guard; else
4. (a lightweight tag with no section anywhere) the bare CHANGELOG link
   ``extract_release_notes`` emits for a missing section.

Each Release is created with ``gh release create <tag> --verify-tag
--notes-file <file> --latest=false`` so it can never take the Latest badge,
and a tag missing on the remote is refused rather than created. Oldest tags are
created first so the Releases tab lists them in version order. No tag is moved,
deleted or re-pushed, and ``release.yml`` is not touched.

Needs ``git`` (with the tags fetched: ``git fetch --tags``) and an
authenticated ``gh``.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "Kromatic-Innovation/athenaeum"
#: The same threshold ``release.yml`` passes as ``--max-chars``.
MAX_CHARS = 60_000

_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def _load_extractor():  # type: ignore[no-untyped-def]
    path = Path(__file__).resolve().parent / "extract_release_notes.py"
    spec = importlib.util.spec_from_file_location("extract_release_notes", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@dataclass(frozen=True)
class Planned:
    """One tag's decision. ``body`` is empty for a skip."""

    tag: str
    action: str  # "create" | "skip"
    source: str  # "changelog" | "archive" | "tag-message" | "link-fallback" | "already-released"
    body: str = ""


def version_key(tag: str) -> tuple[int, int, int]:
    """Numeric sort key for ``vX.Y.Z`` (so v0.13.5 sorts before v0.13.10)."""
    m = _TAG_RE.match(tag)
    if not m:
        raise ValueError(f"not a vX.Y.Z tag: {tag!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def _guard_tag_message(message: str, *, tag: str, repo: str, max_chars: int) -> str:
    """Apply the size guard to a tag message: cut on a line boundary with a link."""
    text = message.strip("\n") + "\n"
    if len(text) <= max_chars:
        return text
    link = f"https://github.com/{repo}/releases/tag/{tag}"
    notice = f"\n\n… truncated — tag message: {link}\n"
    ex = _load_extractor()
    return ex._truncate_on_boundary(text, max_chars - len(notice)).rstrip("\n") + notice


def plan_backfill(
    *,
    tags: Sequence[str],
    released: set[str],
    changelog_text: str,
    archive_text: str,
    tag_messages: dict[str, str],
    repo: str = DEFAULT_REPO,
    max_chars: int = MAX_CHARS,
) -> list[Planned]:
    """Decide, for every ``vX.Y.Z`` tag in *tags*, whether to create a Release.

    Pure: no I/O, no network. *tag_messages* maps a tag to its annotated
    message; a lightweight tag is absent (or maps to an empty string). Returns
    the plan oldest version first.
    """
    ex = _load_extractor()
    plan: list[Planned] = []
    for tag in sorted((t for t in tags if _TAG_RE.match(t)), key=version_key):
        if tag in released:
            plan.append(Planned(tag, "skip", "already-released"))
            continue
        version = tag[1:]
        for source, text in (("changelog", changelog_text), ("archive", archive_text)):
            if ex.extract_section(text, version) is not None:
                body = ex.build_release_notes(
                    changelog_text=text,
                    version=version,
                    repo=repo,
                    tag=tag,
                    max_chars=max_chars,
                )
                plan.append(Planned(tag, "create", source, body))
                break
        else:
            message = tag_messages.get(tag, "").strip()
            if message:
                body = _guard_tag_message(message, tag=tag, repo=repo, max_chars=max_chars)
                plan.append(Planned(tag, "create", "tag-message", body))
            else:
                body = ex.build_release_notes(
                    changelog_text=changelog_text,
                    version=version,
                    repo=repo,
                    tag=tag,
                    max_chars=max_chars,
                )
                plan.append(Planned(tag, "create", "link-fallback", body))
    return plan


# --------------------------------------------------------------------------- #
# I/O edges
# --------------------------------------------------------------------------- #


def _run(cmd: Sequence[str], *, cwd: Path = REPO_ROOT) -> str:
    return subprocess.run(
        list(cmd), cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout


def list_tags() -> list[str]:
    return [t for t in _run(["git", "tag", "-l", "v*"]).split() if t]


def list_released(repo: str) -> set[str]:
    out = _run(
        ["gh", "release", "list", "-R", repo, "--limit", "1000", "--json", "tagName"]
    )
    return {row["tagName"] for row in json.loads(out)}


def annotated_messages(tags: Sequence[str]) -> dict[str, str]:
    """Message of each ANNOTATED tag; a lightweight tag is left out (its
    ``%(contents)`` would be the commit message, which is not a tag message)."""
    messages: dict[str, str] = {}
    for tag in tags:
        kind = _run(["git", "for-each-ref", "--format=%(objecttype)", f"refs/tags/{tag}"]).strip()
        if kind == "tag":
            messages[tag] = _run(
                ["git", "for-each-ref", "--format=%(contents)", f"refs/tags/{tag}"]
            )
    return messages


def create_release(
    repo: str, item: Planned, runner: Callable[..., object] = subprocess.run
) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        notes = Path(tmp) / "notes.md"
        notes.write_text(item.body, encoding="utf-8")
        runner(
            [
                "gh", "release", "create", item.tag,
                "-R", repo,
                "--title", item.tag,
                "--verify-tag",
                "--notes-file", str(notes),
                "--latest=false",
            ],
            check=True,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--apply",
        action="store_true",
        help="create the releases (default is a dry-run that only prints the plan)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the plan and create nothing (the default; wins over --apply)",
    )
    parser.add_argument("--repo", default=DEFAULT_REPO, help="owner/name")
    parser.add_argument("--changelog", type=Path, default=REPO_ROOT / "CHANGELOG.md")
    parser.add_argument(
        "--archive", type=Path, default=REPO_ROOT / "CHANGELOG-archive.md"
    )
    args = parser.parse_args(argv)
    apply = args.apply and not args.dry_run

    tags = list_tags()
    plan = plan_backfill(
        tags=tags,
        released=list_released(args.repo),
        changelog_text=args.changelog.read_text(encoding="utf-8"),
        archive_text=(
            args.archive.read_text(encoding="utf-8") if args.archive.exists() else ""
        ),
        tag_messages=annotated_messages(tags),
        repo=args.repo,
    )
    to_create = [p for p in plan if p.action == "create"]
    for item in plan:
        if item.action == "skip":
            print(f"skip    {item.tag}  (already released)")
        else:
            print(
                f"{'create' if apply else 'would create'}  {item.tag}  "
                f"source={item.source}  body={len(item.body)} chars"
            )
    print(
        f"{len(plan) - len(to_create)} already released, {len(to_create)} to create"
        + ("" if apply else " (dry-run; pass --apply to create)")
    )
    if not apply:
        return 0
    for item in to_create:
        create_release(args.repo, item)
        print(f"created {item.tag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
