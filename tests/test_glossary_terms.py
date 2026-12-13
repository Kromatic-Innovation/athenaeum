"""The glossary lint passes on the README and guides and catches a planted synonym
(athenaeum#3394)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "check_glossary_terms", ROOT / "scripts" / "check_glossary_terms.py"
)
assert _spec and _spec.loader
cgt = importlib.util.module_from_spec(_spec)
sys.modules["check_glossary_terms"] = cgt
_spec.loader.exec_module(cgt)

_GLOSSARY = """# Glossary

## Retired terms

| Retired | Use instead | Still fine as |
|---|---|---|
| knowledge root | knowledge directory | |
| sidecar | per-turn recall | sidecar file |
"""


def _tree(tmp_path: Path, body: str) -> Path:
    (tmp_path / "docs" / "guides").mkdir(parents=True)
    (tmp_path / "docs" / "glossary.md").write_text(_GLOSSARY)
    (tmp_path / "README.md").write_text("# Readme\n")
    (tmp_path / "docs" / "guides" / "g.md").write_text(body)
    return tmp_path


def test_repo_readme_and_guides_use_only_glossary_terms() -> None:
    assert cgt.check(ROOT, cgt.targets(ROOT)) == []


def test_readme_links_the_glossary() -> None:
    assert "docs/glossary.md" in (ROOT / "README.md").read_text()


def test_planted_synonym_is_reported(tmp_path: Path) -> None:
    root = _tree(tmp_path, "# G\n\nPoint it at your Knowledge Root.\n")
    problems = cgt.check(root, cgt.targets(root))
    assert len(problems) == 1
    assert "docs/guides/g.md:3" in problems[0] and "knowledge directory" in problems[0]


def test_planted_synonym_split_across_a_line_wrap_is_reported(tmp_path: Path) -> None:
    root = _tree(tmp_path, "# G\n\nThe knowledge\nroot is here.\n")
    assert len(cgt.check(root, cgt.targets(root))) == 1


def test_main_exits_nonzero_on_a_planted_synonym(tmp_path: Path) -> None:
    root = _tree(tmp_path, "# G\n\nA sidecar injects pages.\n")
    assert cgt.main(["--root", str(root)]) == 1


def test_code_links_and_qualified_uses_are_allowed(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        "# G\n\nSet `knowledge_root` or `knowledge root`; see [x](sidecar.md) "
        "and [y](docs/knowledge-root.md).\n\n"
        "```\nknowledge root\n```\n\nA sidecar file sits beside the wiki.\n",
    )
    assert cgt.check(root, cgt.targets(root)) == []


def test_an_unbalanced_backtick_does_not_hide_a_term_in_a_later_paragraph(
    tmp_path: Path,
) -> None:
    # A stray backtick must not open a code span that runs across a blank line
    # and masks a retired term several paragraphs later.
    root = _tree(
        tmp_path,
        "# G\n\nA stray ` backtick here.\n\nThe knowledge root is here.\n\nAnother `.\n",
    )
    assert len(cgt.check(root, cgt.targets(root))) == 1


def test_a_shorter_fence_inside_a_longer_one_does_not_close_it(tmp_path: Path) -> None:
    # CommonMark: a closing fence must be at least as long as the opening one,
    # so the ``` line below is content and the block stays masked.
    root = _tree(
        tmp_path,
        "# G\n\n````\n```\nknowledge root\n````\n\nThe knowledge root is here.\n",
    )
    problems = cgt.check(root, cgt.targets(root))
    assert len(problems) == 1 and "g.md:8" in problems[0]
