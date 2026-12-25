# SPDX-License-Identifier: Apache-2.0
"""Guard tests for the single ``DEFAULT_KNOWLEDGE_ROOT`` constant (issue athenaeum#537).

Issue athenaeum#537 collapsed 38 copies of the literal ``Path("~/knowledge")`` — argparse
``--path`` defaults and resolver fallbacks scattered across the ``_cmd_*``
modules — into one constant in :mod:`athenaeum.config`. These tests are the
change-amplification guard the issue's "Suggested verification" section asks
for: they fail if the literal ever creeps back into a second module, or if the
config/librarian defaults drift apart.
"""

from __future__ import annotations

import re
from pathlib import Path

from athenaeum import config, librarian

# The exact source literal the sweep eliminated. Written without the parens so
# this test file itself is not counted by the scan below.
_LITERAL = re.compile(r'Path\(\s*"~/knowledge"\s*\)')

_PKG_DIR = Path(config.__file__).resolve().parent


def _modules_containing_literal() -> list[str]:
    hits = []
    for py in sorted(_PKG_DIR.rglob("*.py")):
        if _LITERAL.search(py.read_text(encoding="utf-8")):
            hits.append(py.name)
    return hits


def test_tilde_literal_appears_in_exactly_one_module() -> None:
    """The ``Path("~/knowledge")`` literal must live in exactly one place."""
    hits = _modules_containing_literal()
    # The literal moved from config.py into config_core.py (athenaeum#3335).
    assert hits == ["config_core.py"], (
        "The default knowledge-root literal must live only in config_core.py "
        f"(issue athenaeum#537); found it in: {hits}"
    )


#: The home the constants below were expanded under: read at import, because the
#: autouse ``_isolate_home`` fixture gives each test its own ``HOME``.
IMPORT_HOME = Path.home()


def test_config_default_is_the_tilde_template() -> None:
    assert config.DEFAULT_KNOWLEDGE_ROOT == Path("~/knowledge")


def test_librarian_default_is_the_expanded_form_of_the_template() -> None:
    """librarian's runtime default is the pre-expanded config template."""
    # Byte-for-byte identical to the former ``Path.home() / "knowledge"`` literal.
    assert librarian.DEFAULT_KNOWLEDGE_ROOT == IMPORT_HOME / "knowledge"
    assert librarian.DEFAULT_RAW_ROOT == IMPORT_HOME / "knowledge" / "raw"
    assert librarian.DEFAULT_WIKI_ROOT == IMPORT_HOME / "knowledge" / "wiki"
