#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Fail when the README or a guide uses a retired synonym (athenaeum#3394).

``docs/glossary.md`` is the single source of truth: its "Retired terms" table
lists each retired phrase, the term to use instead, and (optionally) qualified
phrases that are still fine because they name a different thing (for example
``sidecar file`` for a file beside the wiki).

Scanned: ``README.md`` and ``docs/guides/*.md``. Code spans, fenced blocks and
link targets are ignored, so a command name, config key, file name or env var
that happens to contain a retired phrase never trips it. Matching is
case-insensitive, tolerates a line wrap or hyphen between the words of a
phrase, and accepts a plural ``s``.

Pure stdlib. Usage: ``python scripts/check_glossary_terms.py [--root DIR]``.
Exit 0 when clean, 1 when any retired term is found.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

GLOSSARY = "docs/glossary.md"
_SECTION = "retired terms"
_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
# A code span may wrap a line but never crosses a blank line (a paragraph break),
# so a stray backtick cannot mask a retired term paragraphs later.
_INLINE_CODE = re.compile(r"(`+)((?:(?!\n[ \t]*\n).)+?)\1", re.S)
_LINK_TARGET = re.compile(r"\]\([^)]*\)")
_REFDEF = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*\S+", re.M)
_HTML_TAG = re.compile(r"<[^>\n]+>")


def _phrase_re(phrase: str) -> str:
    words = re.split(r"[\s-]+", phrase.strip())
    return r"\b" + r"[\s-]+".join(re.escape(w) for w in words) + r"s?\b"


def load_rules(root: Path) -> list[tuple[str, str, list[re.Pattern[str]]]]:
    """Return ``(retired, use_instead, allowed_patterns)`` from the glossary table."""
    text = (root / GLOSSARY).read_text(encoding="utf-8")
    in_section = False
    rules = []
    for line in text.splitlines():
        if line.startswith("#"):
            in_section = line.lstrip("# ").strip().lower() == _SECTION
            continue
        if not in_section or not line.startswith("|"):
            continue
        cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
        if len(cells) < 2 or not cells[0] or set(cells[0]) <= {"-", ":", " "}:
            continue
        if cells[0].lower() == "retired":
            continue
        allowed = [a.strip().strip("`") for a in (cells[2] if len(cells) > 2 else "").split(",")]
        rules.append(
            (
                cells[0],
                cells[1],
                [re.compile(_phrase_re(a), re.I) for a in allowed if a],
            )
        )
    if not rules:
        raise SystemExit(f"{GLOSSARY}: no rows under '## Retired terms'")
    return rules


def _mask(text: str) -> str:
    """Blank out fenced blocks, code spans, link targets and HTML, keeping offsets."""
    out, fence = [], None
    for line in text.splitlines(keepends=True):
        m = _FENCE.match(line)
        if fence is None and m:
            fence = m.group(1)  # the opening run: closed only by a run as long or longer
            out.append(re.sub(r"[^\n]", " ", line))
        elif fence is not None:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            out.append(re.sub(r"[^\n]", " ", line))
        else:
            out.append(line)
    masked = "".join(out)
    for pat in (_INLINE_CODE, _LINK_TARGET, _REFDEF, _HTML_TAG):
        masked = pat.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), masked)
    return masked


def scan(
    text: str, rules: list[tuple[str, str, list[re.Pattern[str]]]]
) -> list[tuple[int, str, str]]:
    masked = _mask(text)
    found = []
    for retired, instead, allowed in rules:
        spans = [m.span() for pat in allowed for m in pat.finditer(masked)]
        for m in re.finditer(_phrase_re(retired), masked, re.I):
            if any(s <= m.start() and m.end() <= e for s, e in spans):
                continue
            found.append((masked.count("\n", 0, m.start()) + 1, retired, instead))
    return sorted(found)


def targets(root: Path) -> list[str]:
    guides = sorted(p.relative_to(root).as_posix() for p in (root / "docs/guides").glob("*.md"))
    return ["README.md", *guides]


def check(root: Path, files: list[str]) -> list[str]:
    rules = load_rules(root)
    problems = []
    for rel in files:
        text = (root / rel).read_text(encoding="utf-8")
        for line, retired, instead in scan(text, rules):
            problems.append(
                f"{rel}:{line}: retired term '{retired}' -> use '{instead}' (see {GLOSSARY})"
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = ap.parse_args(argv)
    problems = check(args.root, targets(args.root))
    for p in problems:
        print(p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
