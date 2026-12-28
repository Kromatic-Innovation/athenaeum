# SPDX-License-Identifier: Apache-2.0
"""Every file under ``scripts/`` is referenced somewhere (athenaeum#3384).

A script nothing refers to is dead weight that still gets read, linted and
mistaken for a supported tool. "Referenced" means the file name appears in a
workflow, a test, a document, another script, or a top-level project file.
A script kept on purpose without such a reference goes in ``ALLOW_LIST`` with
the reason; an entry that is no longer needed fails the test so the list
cannot rot.
"""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"

#: script path (relative to ``scripts/``) -> why it stays without a reference.
ALLOW_LIST: dict[str, str] = {
    "rewrite_config_imports.py": (
        "one-off rewrite for athenaeum#3344, kept so its diff can be reproduced"
    ),
}

_SEARCH_DIRS = (".github", "tests", "docs", "scripts", "measurements", "skills", "tools")
_SEARCH_FILES = ("README.md", "CONTRIBUTING.md", "AGENTS.md", "pyproject.toml")
_TEXT_SUFFIXES = {".py", ".sh", ".md", ".yml", ".yaml", ".toml", ".txt", ".json", ""}


def _corpus() -> dict[Path, str]:
    paths: list[Path] = [REPO / f for f in _SEARCH_FILES]
    for d in _SEARCH_DIRS:
        root = REPO / d
        if root.is_dir():
            paths.extend(p for p in root.rglob("*") if p.is_file() and p.suffix in _TEXT_SUFFIXES)
    out: dict[Path, str] = {}
    for p in paths:
        if p.resolve() == Path(__file__).resolve() or not p.is_file():
            continue
        try:
            out[p] = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
    return out


def _scripts() -> list[Path]:
    return sorted(
        p
        for p in SCRIPTS.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    )


def _referenced(script: Path, corpus: dict[Path, str]) -> bool:
    return any(script.name in text for path, text in corpus.items() if path != script)


def test_every_script_is_referenced_or_allow_listed() -> None:
    corpus = _corpus()
    orphans = [
        str(s.relative_to(SCRIPTS))
        for s in _scripts()
        if not _referenced(s, corpus) and str(s.relative_to(SCRIPTS)) not in ALLOW_LIST
    ]
    assert not orphans, (
        f"scripts nothing refers to: {orphans}. Delete them, reference them "
        "from a workflow/test/doc, or add them to ALLOW_LIST with a reason."
    )


def test_allow_list_has_no_stale_entries() -> None:
    corpus = _corpus()
    scripts = {str(s.relative_to(SCRIPTS)): s for s in _scripts()}
    stale = [
        rel
        for rel in ALLOW_LIST
        if rel not in scripts or _referenced(scripts[rel], corpus)
    ]
    assert not stale, f"ALLOW_LIST entries that are missing or now referenced: {stale}"
    assert all(ALLOW_LIST.values()), "every ALLOW_LIST entry needs a reason"
