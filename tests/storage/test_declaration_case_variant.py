# SPDX-License-Identifier: Apache-2.0
"""A case variant of the store declaration is never pinned as this install's own (athenaeum#3300).

Runs in the macOS ``storage suite on a folding volume`` job: it needs a volume where
``_store/Access.yaml`` and ``_store/access.yaml`` are one file.
"""

from __future__ import annotations

from pathlib import Path

from tests.env_contract import require
from tests.fixtures.two_clone_harness import git
from tests.test_access_arrival import Wired, _declaration


def test_a_case_variant_declaration_is_not_pinned_as_local(tmp_path: Path) -> None:
    require("case_folding_volume")
    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    root = w.h.first.root
    git(root, "mv", "_store/access.yaml", "_store/tmp.yaml")
    git(root, "mv", "_store/tmp.yaml", "_store/Access.yaml")
    (root / "_store/Access.yaml").write_text(_declaration(rights="read,answer,compile"))
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "case variant")
    assert w.h.first.push().ok
    w.pull()
    assert not {"answer", "compile"} & w.rights()
