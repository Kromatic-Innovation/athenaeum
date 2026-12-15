# SPDX-License-Identifier: Apache-2.0
"""The ``v0.35.0`` public-signature snapshot and its generator (athenaeum#3919).

``scripts/public_signatures.py`` reads public signatures from source (AST only), and
``tests/fixtures/public_signatures_v0.35.0.json`` is its output for the ``v0.35.0`` tag,
committed because CI's test jobs clone without tags. These tests pin the generator's
determinism and the fixture's canonical form. The check that every public signature
changed since ``v0.35.0`` is named in the CHANGELOG comes with the final pull request of
athenaeum#3919, once the waves have stopped changing signatures.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.storage_wave.test_storage_boundary import REPO, _load_script

FIXTURE = REPO / "tests" / "fixtures" / "public_signatures_v0.35.0.json"

sigs = _load_script("public_signatures")


def test_the_generator_is_deterministic_on_the_working_tree() -> None:
    sources = sigs.working_tree_sources()
    first = sigs.render(sigs.extract(sources), "x")
    again = sigs.render(sigs.extract(sigs.working_tree_sources()), "x")
    reordered = sigs.render(sigs.extract(dict(reversed(list(sources.items())))), "x")
    assert first == again == reordered
    assert json.loads(first)["functions"], "the working tree has public functions"


def test_the_committed_snapshot_is_canonical_and_from_v0_35_0() -> None:
    text = FIXTURE.read_text(encoding="utf-8")
    snapshot = json.loads(text)
    assert snapshot["generated_from"] == "v0.35.0"
    assert snapshot["format"] == sigs.FORMAT
    assert set(snapshot) == {"format", "functions", "generated_from", "public"}
    body = {k: v for k, v in snapshot.items() if k != "generated_from"}
    assert sigs.render(body, "v0.35.0") == text, "regenerate the fixture with the script"
    for params in snapshot["functions"].values():
        for name, kind, annotation, has_default in params:
            assert isinstance(name, str) and isinstance(annotation, str)
            assert kind in sigs.KINDS
            assert isinstance(has_default, bool)
    functions = snapshot["functions"]
    assert snapshot["public"]["athenaeum.run"] == "athenaeum.librarian.run"
    assert "athenaeum.librarian.run" in functions


def _has_tag(tag: str) -> bool:
    done = subprocess.run(
        ["git", "cat-file", "-e", f"{tag}^{{commit}}"], cwd=REPO, capture_output=True, check=False
    )
    return done.returncode == 0


@pytest.mark.skipif(not _has_tag("v0.35.0"), reason="this clone has no v0.35.0 tag (CI is shallow)")
def test_regenerating_from_the_tag_gives_the_committed_snapshot() -> None:
    text = sigs.render(sigs.extract(sigs.ref_sources("v0.35.0")), "v0.35.0")
    assert text == FIXTURE.read_text(encoding="utf-8")


_TREE = {
    "src/athenaeum/__init__.py": (
        "__all__ = ['run', 'K']\n"
        "_LAZY_EXPORTS: dict[str, str] = {'run': 'athenaeum.lib'}\n"
        "_STORAGE_EXPORTS: dict[str, str] = {'Ref': 'Ref', 'opened': 'opened'}\n"
        "from athenaeum.klass import K\n"
    ),
    "src/athenaeum/lib.py": (
        "__all__: list[str] = ['run']\n"
        "__all__ += ['later']\n"
        "def run(store, /, a: int, *rest, b: 'Path' = None, **kw) -> None: ...\n"
        "async def later(*, c) -> None: ...\n"
        "def hidden(x): ...\n"
    ),
    "src/athenaeum/klass.py": (
        "class K:\n"
        "    def __init__(self, store): ...\n"
        "    def go(self, n=1): ...\n"
        "    def _private(self): ...\n"
        "    @property\n"
        "    def size(self): ...\n"
    ),
    "src/athenaeum/storage/__init__.py": (
        "__all__ = ['dir_view', 'Ref', 'load', 'Alias']\n"
        "_W = 'athenaeum.storage.wiki_dir'\n"
        "_TYPE_ALIASES = frozenset({'Alias'})\n"
        "_FACADE_NAMES: dict[str, tuple[str, str]] = {\n"
        "    **dict.fromkeys(('dir_view',), (_W, '')),\n"
        "    'opened': ('athenaeum.storage.facade', 'open_store'),\n"
        "}\n"
        "_LOADING_NAMES = frozenset({'load'})\n"
    ),
    "src/athenaeum/storage/wiki_dir.py": "def dir_view(root, *, mode=0): ...\n",
    "src/athenaeum/storage/facade.py": "def open_store(config, root): ...\n",
    "src/athenaeum/storage/loading.py": "from .helpers import load\n",
    "src/athenaeum/storage/helpers.py": "def load(path): ...\n",
    "src/athenaeum/storage/routing.py": "class Ref:\n    def __init__(self, name): ...\n",
    "src/athenaeum/storage/transition.py": "Alias = int\n",
    "src/athenaeum/documented.py": (
        "def named(x): ...\n"
        "class Shown:\n"
        "    def go(self): ...\n"
        "def unnamed(): ...\n"
        "LIMIT = 3\n"
    ),
    "docs/reference/api.md": (
        "Call `athenaeum.documented.named` or `athenaeum.documented.Shown.go`; "
        "`athenaeum.documented.LIMIT` and the module `athenaeum.documented` are not "
        "signatures, and `athenaeum.nowhere.thing` names nothing.\n"
    ),
    "docs/other/guide.md": "`athenaeum.documented.unnamed` is outside docs/reference.\n",
}


def test_the_generator_reads_every_public_form() -> None:
    snap = sigs.extract(_TREE)
    assert snap["public"] == {
        "athenaeum.K": "athenaeum.klass.K",
        "athenaeum.Ref": "athenaeum.storage.routing.Ref",
        "athenaeum.opened": "athenaeum.storage.facade.open_store",
        "athenaeum.run": "athenaeum.lib.run",
        "athenaeum.lib.later": "athenaeum.lib.later",
        "athenaeum.lib.run": "athenaeum.lib.run",
        "athenaeum.documented.Shown": "athenaeum.documented.Shown",
        "athenaeum.documented.named": "athenaeum.documented.named",
        "athenaeum.storage.Alias": None,
        "athenaeum.storage.Ref": "athenaeum.storage.routing.Ref",
        "athenaeum.storage.dir_view": "athenaeum.storage.wiki_dir.dir_view",
        "athenaeum.storage.load": "athenaeum.storage.helpers.load",
        "athenaeum.storage.opened": "athenaeum.storage.facade.open_store",
    }
    assert snap["functions"] == {
        "athenaeum.documented.Shown.go": [["self", "positional", "", False]],
        "athenaeum.documented.named": [["x", "positional", "", False]],
        "athenaeum.klass.K.__init__": [
            ["self", "positional", "", False],
            ["store", "positional", "", False],
        ],
        "athenaeum.klass.K.go": [
            ["self", "positional", "", False],
            ["n", "positional", "", True],
        ],
        "athenaeum.lib.later": [["c", "keyword_only", "", False]],
        "athenaeum.lib.run": [
            ["store", "positional_only", "", False],
            ["a", "positional", "int", False],
            ["rest", "var_positional", "", False],
            ["b", "keyword_only", "'Path'", True],
            ["kw", "var_keyword", "", False],
        ],
        "athenaeum.storage.facade.open_store": [
            ["config", "positional", "", False],
            ["root", "positional", "", False],
        ],
        "athenaeum.storage.helpers.load": [["path", "positional", "", False]],
        "athenaeum.storage.routing.Ref.__init__": [
            ["self", "positional", "", False],
            ["name", "positional", "", False],
        ],
        "athenaeum.storage.wiki_dir.dir_view": [
            ["root", "positional", "", False],
            ["mode", "keyword_only", "", True],
        ],
    }


def test_a_module_that_does_not_parse_stops_the_generator() -> None:
    broken = dict(_TREE)
    broken["src/athenaeum/broken.py"] = "def (:\n"
    with pytest.raises(ValueError, match="src/athenaeum/broken.py does not parse"):
        sigs.extract(broken)


def test_negative_control_a_changed_signature_changes_the_snapshot() -> None:
    before = sigs.render(sigs.extract(_TREE), "x")
    changed = dict(_TREE)
    changed["src/athenaeum/storage/wiki_dir.py"] = "def dir_view(store, *, mode=0): ...\n"
    assert sigs.render(sigs.extract(changed), "x") != before


def test_the_script_writes_the_file_it_is_asked_for(tmp_path: Path) -> None:
    out = tmp_path / "snap.json"
    assert sigs.main(["--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["generated_from"] == "working-tree"
