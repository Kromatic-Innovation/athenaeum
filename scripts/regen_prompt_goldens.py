#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regenerate the prompt goldens and ``docs/design/prompts.md`` (athenaeum#3520).

Run after any intentional prompt-text change::

    python scripts/regen_prompt_goldens.py

Writes one golden per registered prompt under ``tests/data/prompts/``, drops
orphan goldens of renamed or removed prompts, and rewrites
``docs/design/prompts.md``. The renderers live in ``athenaeum.prompt_registry``,
which writes no file; this script is the writer.
"""

from __future__ import annotations

from pathlib import Path

from athenaeum.prompt_registry import PROMPTS, render_docs, render_golden


def _repo_root() -> Path:
    for base in (Path(__file__).resolve(), Path.cwd().resolve()):
        for parent in (base, *base.parents):
            if (parent / "pyproject.toml").is_file() and (parent / "src" / "athenaeum").is_dir():
                return parent
    raise RuntimeError("could not locate repo root (pyproject.toml + src/athenaeum)")


def write_goldens_and_docs(root: Path | None = None) -> None:
    """Regenerate every golden under tests/data/prompts/ and docs/design/prompts.md."""
    root = root or _repo_root()
    golden_dir = root / "tests" / "data" / "prompts"
    golden_dir.mkdir(parents=True, exist_ok=True)
    valid = {f"{name}.txt" for name in PROMPTS}
    for existing in golden_dir.glob("*.txt"):
        if existing.name not in valid:  # drop orphan goldens for renamed/removed prompts
            existing.unlink()
    for name in PROMPTS:
        (golden_dir / f"{name}.txt").write_text(render_golden(name), encoding="utf-8")
    (root / "docs" / "design" / "prompts.md").write_text(render_docs(), encoding="utf-8")


def main() -> int:
    write_goldens_and_docs()
    print(f"wrote {len(PROMPTS)} goldens + docs/design/prompts.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
