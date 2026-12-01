"""Every ``read_blob`` call site in src/ must be classified (athenaeum#3127).

``read_blob`` is path-dependent: with ``path`` the blob is smudged through the
repo's filters, without it the raw stored bytes come back. A new caller must be
added below with its classification, so the choice is made deliberately.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "athenaeum"

# module file -> whether each read_blob call passes path (sorted, ``False`` first)
ALLOWED: dict[str, tuple[bool, ...]] = {
    # Raw: right for an ancestor written by write_blob (never cleaned). Wrong under a
    # clean/smudge filter for an ancestor recorded at raise acceptance (a clean-form
    # hash-object id); the call-site comment names the gap.
    "raise_supersede.py": (False,),
    # Filtered: committed page blob, compared with and written over the checkout.
    "sync_integrate.py": (True,),
    # Raw: ``GitHistory.read_pinned`` reads a blob ``GitHistory.pin`` wrote with
    # write_blob (never cleaned), so its stored bytes are exactly what was put in.
    #
    # With path: ``Repository.read_blob`` (athenaeum#3519) forwards its own caller's
    # ``path`` (``None`` for a raw read). It decides nothing itself; the caller of the
    # handle is the one that follows the rule in ``read_blob``'s docstring.
    "storage/backends/git.py": (False, True),
}


# Call sites that may exist, classified for when they do (a lane that adds one lands it
# together with the call; until then the table is not asserted against).
OPTIONAL: dict[str, tuple[bool, ...]] = {
    # Raw: ``read_git_blob`` reads the blob id a page-recompile apply recorded, the sha1 of
    # the working-tree bytes the apply read, and re-hashes what it gets back; a filtered
    # read would make that check fail.
    "page_recompile_undo.py": (False,),
}


def _calls() -> dict[str, list[bool]]:
    found: dict[str, list[bool]] = {}
    for py in sorted(SRC.rglob("*.py")):
        if py.name == "store.py":
            continue
        for node in ast.walk(ast.parse(py.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", None)
            if name == "read_blob":
                has_path = len(node.args) >= 3 or any(k.arg == "path" for k in node.keywords)
                found.setdefault(str(py.relative_to(SRC)), []).append(has_path)
    return found


def test_read_blob_call_sites_are_classified() -> None:
    found = _calls()
    expected = {**ALLOWED, **{k: v for k, v in OPTIONAL.items() if k in found}}
    assert {k: tuple(sorted(v)) for k, v in found.items()} == expected
