#!/usr/bin/env python3
"""Check every relative link and anchor in the git-tracked Markdown files.

External URLs (anything with a scheme, or starting ``//``) are not checked.
A link is broken when its target file or directory does not exist, or when its
``#anchor`` names no heading or explicit ``<a id=...>`` / ``<a name=...>``
anchor in the target Markdown file.

Heading anchors follow GitHub's rule: lowercase, drop punctuation except
hyphens and underscores, spaces become hyphens, and a repeated heading gets
``-1``, ``-2`` ... appended.

Pure stdlib. Usage: ``python scripts/check_doc_links.py [--root DIR]``.
Exit 0 when clean, 1 when any link is broken.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_ATX = re.compile(r"^\s{0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_SETEXT = re.compile(r"^\s{0,3}(=+|-+)[ \t]*$")
_INLINE_CODE = re.compile(r"(`+)(.+?)\1")
_LINK = re.compile(
    r"!?\[(?:[^\[\]]|\[[^\]]*\])*\]"
    r"\(\s*(<[^>]*>|[^()\s]*(?:\([^()\s]*\)[^()\s]*)*)(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)"
)
_REFDEF = re.compile(r"^\s{0,3}\[(?!\^)[^\]]+\]:\s*(<[^>]*>|\S+)")
_HTML_ANCHOR = re.compile(r"<\w+\b[^>]*?\b(?:id|name)\s*=\s*[\"']([^\"']+)[\"']", re.I)
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _blank(match: re.Match[str]) -> str:
    return " " * len(match.group(0))


def _scan_lines(text: str):
    """Yield ``(lineno, line)`` for lines outside fenced code blocks."""
    fence: str | None = None
    for no, line in enumerate(text.splitlines(), 1):
        m = _FENCE.match(line)
        if fence is None:
            if m:
                fence = m.group(1)[0]
                continue
            yield no, line
        elif m and m.group(1)[0] == fence:
            fence = None


def slugify(heading: str) -> str:
    """GitHub's heading-to-anchor rule (without duplicate numbering)."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("`", "")
    text = text.lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors_of(text: str) -> set[str]:
    """All anchors a Markdown document exposes."""
    found: set[str] = set()
    seen: dict[str, int] = {}
    prev: str | None = None

    def add(heading: str) -> None:
        slug = slugify(heading.strip())
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        found.add(slug if n == 0 else f"{slug}-{n}")

    for _, line in _scan_lines(text):
        m = _ATX.match(line)
        if m:
            add(m.group(1))
            prev = None
        else:
            s = _SETEXT.match(line)
            if s and prev:
                add(prev)
                prev = None
            else:
                prev = line.strip() or None
        found.update(_HTML_ANCHOR.findall(line))
    return found


def _targets(text: str):
    """Yield ``(lineno, target)``; links may span lines inside a paragraph."""
    kept = {no: line for no, line in _scan_lines(text)}
    total = len(text.splitlines())
    cleaned = "\n".join(
        _INLINE_CODE.sub(_blank, kept[no]) if no in kept else "" for no in range(1, total + 1)
    )
    for m in _LINK.finditer(cleaned):
        yield cleaned.count("\n", 0, m.start(1)) + 1, m.group(1)
    for no, line in enumerate(cleaned.splitlines(), 1):
        ref = _REFDEF.match(line)
        if ref:
            yield no, ref.group(1)


def check(root: Path, files: list[str]) -> list[str]:
    """Return one ``file:line: message`` string per broken link."""
    root = root.resolve()
    cache: dict[Path, set[str]] = {}
    problems: list[str] = []
    for rel in files:
        src = root / rel
        text = src.read_text(encoding="utf-8", errors="replace")
        for no, raw in _targets(text):
            target = raw.strip()
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1]
            if not target or _SCHEME.match(target) or target.startswith("//"):
                continue
            path_part, _, anchor = target.partition("#")
            path_part = unquote(path_part.split("?", 1)[0])
            anchor = unquote(anchor)
            if path_part == "":
                dest = src
            elif path_part.startswith("/"):
                dest = root / path_part.lstrip("/")
            else:
                dest = src.parent / path_part
            where = f"{rel}:{no}"
            if not dest.exists():
                problems.append(f"{where}: {target}: no such file or directory")
                continue
            if anchor and dest.is_file() and dest.suffix.lower() == ".md":
                if dest not in cache:
                    cache[dest] = anchors_of(dest.read_text(encoding="utf-8", errors="replace"))
                if anchor.lower() not in {a.lower() for a in cache[dest]}:
                    problems.append(f"{where}: {target}: no heading or anchor '{anchor}'")
    return problems


def tracked_markdown(root: Path) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "*.md"], cwd=root, capture_output=True, text=True, check=True
    )
    return [f for f in out.stdout.splitlines() if (root / f).is_file()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = ap.parse_args(argv)
    problems = check(args.root, tracked_markdown(args.root))
    for p in problems:
        print(p)
    if problems:
        print(f"{len(problems)} broken link(s)", file=sys.stderr)
        return 1
    print("all documentation links resolve")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
