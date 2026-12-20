# SPDX-License-Identifier: Apache-2.0
"""Storage boundary lint, enforcing (athenaeum#3241, storage epic athenaeum#3221).

``src/athenaeum/storage/`` is the only package that touches files, git or
subprocesses. This module walks the AST of every other module under
``src/athenaeum`` and reports each direct access as one failing case per
module::

    pytest tests/storage_wave/test_storage_boundary.py

The per-module cases run in the default selection and any hit fails them
(athenaeum#3225): a hit is fixed by changing the code, never by an exception.
Each wave lane lists its finished modules in
``tests/storage_wave/done/<lane>.txt``; ``test_done_ratchet.py`` checks them too.

Rules (``Hit.rule``):

R1  file call: built-in, ``builtins``, ``io`` and ``os`` ``open``;
    ``io.FileIO``; ``os.{fdopen,write,read,replace,rename,renames,remove,
    removedirs,unlink,makedirs,mkdir,rmdir,walk,listdir,scandir,stat,lstat,
    chmod,fchmod,chown,truncate,fsync,utime,link,symlink}``; ``os.path.{exists,
    isfile,isdir,islink,getmtime,getsize,realpath}``; ``shutil.*``, ``glob.*``,
    ``tempfile.*``, ``fcntl.*``; ``sqlite3.connect``; ``gzip.{open,GzipFile}``,
    ``tarfile.{open,TarFile}``, ``zipfile.ZipFile``, ``shelve.open``,
    ``dbm.open`` and ``dbm.<backend>.open``; ``logging.FileHandler``,
    ``logging.handlers.*FileHandler`` and ``logging.basicConfig(filename=...)``;
    ``bind`` on a socket in a module that imports ``socket``; and
    ``importlib.import_module`` or ``__import__`` of one of those modules by a
    constant name.
R2  Path method: ``read_text`` ... ``chmod``, and ``replace`` with one
    positional argument and no keyword. A receiver that is itself a module (an
    ``import x`` alias, a dotted ``import x.y`` name, or an athenaeum module)
    is skipped: those are module functions, covered by R1. An attribute of a
    module is not a module, so ``config.WIKI_ROOT.read_text()`` is a hit.
    Calls into ``athenaeum.storage.local`` are the sanctioned seam and are
    exempt however it was imported.
R3  process: any ``subprocess.*``, ``multiprocessing.*``, ``os.system``,
    ``os.popen``, ``os.exec*``, ``os.spawn*``, ``os.posix_spawn*``,
    ``pty.spawn``, ``asyncio.create_subprocess_{exec,shell}``;
    ``importlib.import_module`` or ``__import__`` of ``subprocess``, ``pty`` or
    ``multiprocessing`` by a constant name; and ``__import__`` of a name that
    is not a constant.
R4  a string constant ``".git"`` or ending ``/.git`` (docstrings excluded).
R5  import of ``athenaeum.store``, ``atomic_io``, ``runlock``, ``sync_lease``,
    ``store_conformance``, a storage submodule other than ``storage.local``, or
    a name outside ``athenaeum.storage.__all__``.
R6  ``getattr(x, "<name>")`` where the constant is an R1 or R2 name.
R7  a lambda or a module-local function as the target of ``handoff(...).call``.
R8  ``Caller.system`` or ``acting_as`` in a module that is not tier 7 or 8
    (``tests/fixtures/tier_map.txt``).

The lint is syntactic: it follows import aliases but not variables, so a Path
held in a variable is caught by its method name, not by its type.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "athenaeum"
TIER_MAP = REPO / "tests" / "fixtures" / "tier_map.txt"

RULES = ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8")

_OS_FILE_NAMES = frozenset(
    "open fdopen write read replace rename remove unlink makedirs mkdir rmdir walk listdir "
    "scandir stat lstat chmod fchmod fsync utime link symlink truncate chown renames "
    "removedirs".split()
)
_OSPATH_FILE_NAMES = frozenset("exists isfile isdir islink getmtime getsize realpath".split())
_R1_EXACT = (
    {"open", "builtins.open", "io.open", "io.FileIO", "sqlite3.connect", "logging.FileHandler"}
    | {"gzip.open", "gzip.GzipFile", "tarfile.open", "tarfile.TarFile", "zipfile.ZipFile"}
    | {"shelve.open", "dbm.open"}
    | {f"os.{name}" for name in _OS_FILE_NAMES}
    | {f"os.path.{name}" for name in _OSPATH_FILE_NAMES}
)
_R1_PREFIXES = ("shutil.", "glob.", "tempfile.", "fcntl.")
_R2_METHODS = frozenset(
    "read_text read_bytes write_text write_bytes open touch mkdir unlink rmdir rename glob "
    "rglob iterdir walk exists is_file is_dir is_symlink stat lstat resolve symlink_to "
    "hardlink_to chmod replace".split()
)
_R3_PREFIXES = (
    "subprocess.",
    "multiprocessing.",
    "os.exec",
    "os.spawn",
    "os.posix_spawn",
    "asyncio.create_subprocess_",
)
_R3_EXACT = frozenset({"os.system", "os.popen", "pty.spawn"})
#: Modules whose import by a constant name is itself a hit (dynamic import bypass).
_R3_MODULES = frozenset({"subprocess", "pty", "multiprocessing"})
_R1_MODULES = frozenset(
    "builtins io os shutil glob tempfile fcntl sqlite3 gzip tarfile zipfile shelve dbm".split()
)
_DYNAMIC_IMPORTS = frozenset({"importlib.import_module", "__import__"})
_SANCTIONED_SEAM = "athenaeum.storage.local."
_R5_BANNED = frozenset({"store", "atomic_io", "runlock", "sync_lease", "store_conformance"})
_R6_NAMES = _OS_FILE_NAMES | _OSPATH_FILE_NAMES | _R2_METHODS
_ALLOWED_TIERS = frozenset({7, 8})


@dataclass(frozen=True)
class Hit:
    rule: str
    line: int
    detail: str

    def __str__(self) -> str:
        return f"{self.rule} line {self.line}: {self.detail}"


# --------------------------------------------------------------------------
# Shared data: the module list and the tier map
# --------------------------------------------------------------------------


def _load_script(name: str):
    path = REPO / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def modules() -> dict[str, Path]:
    """Every module outside ``storage/``, named as in ``tier_map.txt``."""
    return dict(_load_script("storage_wave_owners").all_modules())


@lru_cache(maxsize=1)
def tier_map() -> dict[str, int]:
    tiers: dict[str, int] = {}
    for line in TIER_MAP.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            name, tier, _group = line.split()
            tiers[name] = int(tier)
    return tiers


@lru_cache(maxsize=1)
def storage_all() -> frozenset[str]:
    """``athenaeum.storage.__all__``, read from the source without importing it."""
    tree = ast.parse((SRC / "storage" / "__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
            and isinstance(node.value, (ast.List, ast.Tuple))
        ):
            return frozenset(
                e.value
                for e in node.value.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            )
    raise AssertionError("athenaeum.storage.__all__ is not a literal list")


# --------------------------------------------------------------------------
# The scanner
# --------------------------------------------------------------------------


class _Scanner(ast.NodeVisitor):
    def __init__(
        self,
        tree: ast.Module,
        *,
        module: str,
        is_package: bool,
        tier: int | None,
        storage_names: frozenset[str],
        known_modules: frozenset[str],
    ) -> None:
        self.hits: list[Hit] = []
        self.tier = tier
        self.storage_names = storage_names
        self.package = f"athenaeum.{module}" if is_package else "athenaeum"
        self.aliases: dict[str, str] = {}
        self.module_roots: set[str] = set()
        self.imported_modules: set[str] = set()
        self.local_functions: set[str] = set()
        self.handoff_vars: set[str] = set()
        self.imports_socket = False
        self.docstrings: set[int] = set()
        self._prepare(tree, known_modules)

    # -- preparation -------------------------------------------------------

    def _absolute(self, node: ast.ImportFrom) -> str:
        if node.level == 0:
            return node.module or ""
        parts = self.package.split(".")
        base = parts[: len(parts) - (node.level - 1)]
        return ".".join([*base, *([node.module] if node.module else [])])

    def _prepare(self, tree: ast.Module, known_modules: frozenset[str]) -> None:
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                first = node.body[0] if node.body else None
                if (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                ):
                    self.docstrings.add(id(first.value))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.local_functions.add(node.name)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".")[0]
                    self.aliases[local] = alias.name if alias.asname else local
                    self.module_roots.add(local)
                    if not alias.asname:
                        parts = alias.name.split(".")
                        self.imported_modules.update(
                            ".".join(parts[:i]) for i in range(1, len(parts) + 1)
                        )
                    if alias.name.split(".")[0] == "socket":
                        self.imports_socket = True
            elif isinstance(node, ast.ImportFrom):
                base = self._absolute(node)
                if base.split(".")[0] == "socket":
                    self.imports_socket = True
                for alias in node.names:
                    local = alias.asname or alias.name
                    self.aliases[local] = f"{base}.{alias.name}" if base else alias.name
                    if base == "athenaeum" and alias.name in known_modules:
                        self.module_roots.add(local)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and self._is_handoff(node.value.func)
            ):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.handoff_vars.add(target.id)

    # -- helpers -----------------------------------------------------------

    def _dotted(self, node: ast.AST) -> str | None:
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            root = self.aliases.get(node.id, node.id)
            return ".".join([root, *reversed(parts)])
        return None

    def _is_handoff(self, func: ast.AST) -> bool:
        dotted = self._dotted(func)
        return bool(dotted) and dotted.startswith("athenaeum.") and dotted.endswith(".handoff")

    def _add(self, rule: str, node: ast.AST, detail: str) -> None:
        hit = Hit(rule, getattr(node, "lineno", 0), detail)
        if hit not in self.hits:
            self.hits.append(hit)

    @staticmethod
    def _io_rule(dotted: str) -> str | None:
        """``R1`` or ``R3`` when *dotted* names a file or process call, else None."""
        if (
            dotted in _R1_EXACT
            or dotted.startswith(_R1_PREFIXES)
            or (dotted.startswith("logging.") and dotted.endswith("FileHandler"))
            or (dotted.startswith("dbm.") and dotted.endswith(".open"))
        ):
            return "R1"
        if dotted in _R3_EXACT or dotted.startswith(_R3_PREFIXES):
            return "R3"
        return None

    def _match_dotted(self, node: ast.AST, dotted: str) -> bool:
        rule = self._io_rule(dotted)
        if rule:
            self._add(rule, node, dotted)
            return True
        tail = dotted.split(".")
        if dotted.startswith("athenaeum.") and (
            tail[-1] == "acting_as"
            or tail[-2:] in (["Caller", "system"], ["RequestContext", "system"])
        ):
            if self.tier not in _ALLOWED_TIERS:
                self._add("R8", node, dotted)
            return True
        return False

    @staticmethod
    def _is_vault_join(func: ast.Attribute) -> bool:
        """``<store>.vault.resolve``: the storage facade's one pointer reveal, not a path call."""
        receiver = func.value
        return (
            func.attr == "resolve"
            and isinstance(receiver, ast.Attribute)
            and receiver.attr == "vault"
        )

    def _receiver_is_module(self, node: ast.AST) -> bool:
        """True when *node* is a module itself, not an attribute of one."""
        if isinstance(node, ast.Name):
            return node.id in self.module_roots
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return False
        return ".".join([node.id, *reversed(parts)]) in self.imported_modules

    def _check_dynamic_import(self, node: ast.Call, dotted: str) -> None:
        arg = node.args[0] if node.args else None
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            if dotted == "__import__":
                self._add("R3", node, "__import__ of a computed name")
            return
        root = arg.value.split(".")[0]
        if root in _R3_MODULES or arg.value == "asyncio.subprocess":
            self._add("R3", node, f"{dotted}({arg.value!r})")
        elif root in _R1_MODULES:
            self._add("R1", node, f"{dotted}({arg.value!r})")

    # -- visitors ----------------------------------------------------------

    def visit_Attribute(self, node: ast.Attribute) -> None:
        dotted = self._dotted(node)
        if dotted and self._match_dotted(node, dotted):
            return
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load) and (node.id in self.aliases or node.id == "open"):
            self._match_dotted(node, self.aliases.get(node.id, node.id))

    def visit_Constant(self, node: ast.Constant) -> None:
        value = node.value
        if (
            isinstance(value, str)
            and id(node) not in self.docstrings
            and (value == ".git" or value.endswith("/.git"))
        ):
            self._add("R4", node, repr(value))

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._check_import(node, alias.name, None)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        base = self._absolute(node)
        for alias in node.names:
            self._check_import(node, base, alias.name)

    def _check_import(self, node: ast.AST, module: str, name: str | None) -> None:
        parts = module.split(".")
        if parts[0] != "athenaeum":
            return
        label = module if name is None else f"from {module} import {name}"
        if len(parts) > 1 and parts[1] in _R5_BANNED:
            self._add("R5", node, label)
        elif len(parts) == 1 and name in _R5_BANNED:
            self._add("R5", node, label)
        elif len(parts) > 2 and parts[1] == "storage" and parts[2] != "local":
            self._add("R5", node, label)
        elif parts[:2] == ["athenaeum", "storage"] and len(parts) == 2 and name is not None:
            if name not in self.storage_names:
                self._add("R5", node, label)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        dotted = self._dotted(func)
        if dotted in _DYNAMIC_IMPORTS:
            self._check_dynamic_import(node, dotted)
        elif dotted == "logging.basicConfig" and any(k.arg == "filename" for k in node.keywords):
            self._add("R1", node, "logging.basicConfig(filename=...)")
        if dotted and dotted.startswith(_SANCTIONED_SEAM):
            pass
        elif isinstance(func, ast.Attribute):
            method = func.attr
            if (
                method in _R2_METHODS
                and not self._receiver_is_module(func.value)
                and not (dotted and self._io_rule(dotted))
                and not self._is_vault_join(func)
            ):
                if method != "replace" or (len(node.args) == 1 and not node.keywords):
                    self._add("R2", node, f".{method}()")
            if method == "bind" and self.imports_socket:
                self._add("R1", node, "socket.bind")
            if method == "call" and self._handoff_receiver(func.value):
                self._check_handoff_target(node)
        elif (
            isinstance(func, ast.Name)
            and func.id == "getattr"
            and "getattr" not in self.aliases
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in _R6_NAMES
        ):
            self._add("R6", node, f"getattr(..., {node.args[1].value!r})")
        self.generic_visit(node)

    def _handoff_receiver(self, value: ast.AST) -> bool:
        if isinstance(value, ast.Call):
            return self._is_handoff(value.func)
        return isinstance(value, ast.Name) and value.id in self.handoff_vars

    def _check_handoff_target(self, node: ast.Call) -> None:
        target = node.args[0] if node.args else None
        for keyword in node.keywords:
            if keyword.arg == "target":
                target = keyword.value
        if isinstance(target, ast.Lambda):
            self._add("R7", node, "handoff().call target is a lambda")
        elif isinstance(target, ast.Name) and target.id in self.local_functions:
            self._add("R7", node, f"handoff().call target {target.id} is a module-local function")


def scan_source(
    source: str,
    *,
    module: str = "synthetic",
    is_package: bool = False,
    tier: int | None = 6,
    storage_names: Iterable[str] | None = None,
    known_modules: Iterable[str] = (),
) -> list[Hit]:
    """Lint one source text. ``tier`` is the module's tier (R8)."""
    tree = ast.parse(source)
    scanner = _Scanner(
        tree,
        module=module,
        is_package=is_package,
        tier=tier,
        storage_names=frozenset(storage_names) if storage_names is not None else storage_all(),
        known_modules=frozenset(known_modules),
    )
    scanner.visit(tree)
    return sorted(scanner.hits, key=lambda h: (h.line, h.rule, h.detail))


@lru_cache(maxsize=1)
def scan_tree() -> dict[str, tuple[Hit, ...]]:
    """Every module under ``src/athenaeum`` outside ``storage/`` mapped to its hits."""
    known = frozenset(modules())
    result: dict[str, tuple[Hit, ...]] = {}
    for name, path in modules().items():
        result[name] = tuple(
            scan_source(
                path.read_text(encoding="utf-8"),
                module=name,
                is_package=path.name == "__init__.py" and path.parent != SRC,
                tier=tier_map().get(name),
                known_modules=known,
            )
        )
    return result


def hit_summary(hits_by_module: dict[str, tuple[Hit, ...]] | None = None) -> dict[str, object]:
    """Totals for a report: hit count, per-rule counts, modules with hits."""
    hits_by_module = scan_tree() if hits_by_module is None else hits_by_module
    per_rule = Counter(h.rule for hits in hits_by_module.values() for h in hits)
    return {
        "total": sum(per_rule.values()),
        "per_rule": {rule: per_rule.get(rule, 0) for rule in RULES},
        "modules_with_hits": sum(1 for hits in hits_by_module.values() if hits),
        "modules": len(hits_by_module),
    }


# --------------------------------------------------------------------------
# The boundary: one case per module
# --------------------------------------------------------------------------


@pytest.mark.parametrize("module", sorted(modules()))
def test_module_touches_nothing_outside_storage(module: str) -> None:
    hits = scan_tree()[module]
    assert not hits, f"{module}: {len(hits)} direct access site(s)\n" + "\n".join(
        f"  {hit}" for hit in hits
    )


# --------------------------------------------------------------------------
# Unit tests: each rule fires, and the look-alikes do not (default selection)
# --------------------------------------------------------------------------

_STORAGE = frozenset({"local", "PageLocator", "open_store"})


def _rules(source: str, **kwargs) -> list[str]:
    kwargs.setdefault("storage_names", _STORAGE)
    return [hit.rule for hit in scan_source(source, **kwargs)]


@pytest.mark.parametrize(
    "source",
    [
        "open('f')",
        "import io\nio.open('f')",
        "import os\nos.open('f', 0)",
        "import os\nos.replace('a', 'b')",
        "import os as o\no.unlink('f')",
        "from os import remove\nremove('f')",
        "import os\nos.path.exists('f')",
        "from os import path as p\np.getsize('f')",
        "import shutil\nshutil.copy('a', 'b')",
        "from shutil import rmtree\nrmtree('d')",
        "import glob\nglob.glob('*')",
        "import tempfile\ntempfile.mkdtemp()",
        "import fcntl\nfcntl.flock(1, 2)",
        "import sqlite3\nsqlite3.connect('db')",
        "import logging\nlogging.FileHandler('f')",
        "import logging.handlers\nlogging.handlers.RotatingFileHandler('f')",
        "import socket\ns = socket.socket()\ns.bind(('', 0))",
        # athenaeum#3481: calls the first version of the lint missed.
        "import builtins\nbuiltins.open('f')",
        "from builtins import open as o\no('f')",
        "import io\nio.FileIO('f')",
        "import os\nos.truncate('f', 0)",
        "import os\nos.chown('f', 0, 0)",
        "import os\nos.renames('a', 'b')",
        "import os\nos.removedirs('d')",
        "import gzip\ngzip.open('f')",
        "from gzip import GzipFile\nGzipFile('f')",
        "import tarfile\ntarfile.open('f')",
        "import zipfile\nzipfile.ZipFile('f')",
        "import shelve\nshelve.open('f')",
        "import dbm\ndbm.open('f')",
        "import dbm.dumb\ndbm.dumb.open('f')",
        "import logging\nlogging.basicConfig(filename='f')",
        "import importlib\nimportlib.import_module('shutil')",
        "__import__('os')",
    ],
)
def test_r1_fires(source: str) -> None:
    assert "R1" in _rules(source)


def test_r1_basicconfig_without_a_filename_is_not_a_hit() -> None:
    assert _rules("import logging\nlogging.basicConfig(level=10)") == []


def test_r1_dynamic_import_of_an_unrelated_module_is_not_a_hit() -> None:
    assert _rules("import importlib\nimportlib.import_module('json')") == []
    assert _rules("import importlib\nimportlib.import_module(name)") == []
    assert _rules("__import__('json')") == []


@pytest.mark.parametrize(
    "method",
    sorted(_R2_METHODS - {"replace"}),
)
def test_r2_fires_on_each_path_method(method: str) -> None:
    assert _rules(f"p.{method}()") == ["R2"]
    assert _rules(f"Path('x').{method}()") == ["R2"]


def test_r2_replace_needs_one_positional_and_no_keywords() -> None:
    assert _rules("p.replace(target)") == ["R2"]
    assert _rules("p.replace(a, b)") == []
    assert _rules("s.replace('a', 'b')") == []
    assert _rules("p.replace(target=t)") == []


def test_r2_does_not_fire_on_dataclasses_replace_or_str_replace() -> None:
    assert _rules("import dataclasses\ndataclasses.replace(x, a=1)") == []
    assert _rules("from dataclasses import replace\nreplace(x, a=1)") == []
    assert _rules("'a-b'.replace('-', '_')") == []
    assert _rules("import dataclasses\ndataclasses.replace(x)") == []


def test_r2_skips_module_receivers() -> None:
    assert _rules("import ast\nast.walk(tree)") == []
    assert _rules("import webbrowser\nwebbrowser.open(u)") == []
    assert _rules("from athenaeum import config\nconfig.stat(x)", known_modules={"config"}) == []
    assert _rules("import xml.etree\nxml.etree.walk(x)") == []


def test_r2_fires_on_a_path_reached_through_a_module_attribute() -> None:
    """athenaeum#3481: an attribute of a module is not a module."""
    kw = {"known_modules": {"config"}}
    assert _rules("from athenaeum import config\nconfig.WIKI_ROOT.read_text()", **kw) == ["R2"]
    assert _rules("import athenaeum.config\nathenaeum.config.WIKI_ROOT.exists()") == ["R2"]
    assert _rules("import os\nos.environ.HOME.read_text()") == ["R2"]


def test_r2_does_not_double_count_an_r1_module_function() -> None:
    assert _rules("import os\nos.path.exists('f')") == ["R1"]


@pytest.mark.parametrize(
    "source",
    [
        "from athenaeum.storage import local\nlocal.read_text(x)",
        "from athenaeum.storage import local as L\nL.write_text(x, 'y')",
        "import athenaeum.storage.local\nathenaeum.storage.local.read_text(x)",
        "import athenaeum.storage.local as L\nL.exists(x)",
        "from athenaeum import storage\nstorage.local.read_text(x)",
        "from athenaeum.storage.local import state\nstate.mkdir(x)",
        "from .storage import local\nlocal.glob(x)",
    ],
)
def test_r2_exempts_storage_local_whatever_the_import_style(source: str) -> None:
    """athenaeum#3481: the sanctioned seam is not a hit however it is imported."""
    assert _rules(source) == []


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess\nsubprocess.run(['x'])",
        "from subprocess import Popen\nPopen(['x'])",
        "import os\nos.system('x')",
        "import os\nos.execvp('x', [])",
        "import os\nos.spawnl(0, 'x')",
        "import pty\npty.spawn('x')",
        # athenaeum#3481: calls the first version of the lint missed.
        "import os\nos.popen('x')",
        "import os\nos.posix_spawn('x', [], {})",
        "import os\nos.posix_spawnp('x', [], {})",
        "import asyncio\nasyncio.create_subprocess_exec('x')",
        "import asyncio\nasyncio.create_subprocess_shell('x')",
        "import importlib\nimportlib.import_module('subprocess')",
        "from importlib import import_module\nimport_module('subprocess')",
        "__import__('subprocess')",
        "__import__(name)",
        "import multiprocessing\nmultiprocessing.Process(target=f)",
        "from multiprocessing import Pool\nPool(2)",
    ],
)
def test_r3_fires(source: str) -> None:
    assert "R3" in _rules(source)


def test_r4_fires_on_git_literals_but_not_docstrings_or_lookalikes() -> None:
    assert _rules("x = root / '.git'") == ["R4"]
    assert _rules("x = '/a/b/.git'") == ["R4"]
    assert _rules("x = f'{root}/.git'") == ["R4"]
    assert _rules("x = '.gitignore'") == []
    assert _rules("x = 'digit'") == []
    assert _rules('"""Probes .git"""\nx = 1') == []
    assert _rules("def f():\n    '.git'\n    return 1") == []


@pytest.mark.parametrize(
    "source",
    [
        "import athenaeum.store",
        "from athenaeum.store import commit",
        "from athenaeum import store",
        "from athenaeum import atomic_io",
        "from athenaeum.runlock import acquire",
        "from athenaeum.sync_lease import Lease",
        "from athenaeum.store_conformance import run",
        "from . import store",
        "from .store import commit",
        "from athenaeum.storage.loading import load_config",
        "from athenaeum.storage import loading",
        "import athenaeum.storage.routing",
        "from athenaeum.storage import not_exported",
        "from athenaeum.storage import *",
    ],
)
def test_r5_fires(source: str) -> None:
    assert _rules(source) == ["R5"]


@pytest.mark.parametrize(
    "source",
    [
        "from athenaeum.storage import local",
        "from athenaeum.storage import PageLocator, open_store",
        "from athenaeum.storage.local import state",
        "import athenaeum.storage.local",
        "import athenaeum.storage",
        "from athenaeum import storage",
        "import json",
    ],
)
def test_r5_allows_storage_local_and_exported_names(source: str) -> None:
    assert _rules(source) == []


#: Every name athenaeum#3519 exports for the wave lanes (the repository handle, its
#: results and errors, the run lock and the legacy store names).
_WAVE_API_NAMES = (
    "HistoryError WorkingTreeNotCleanError HistoryMismatchError CapabilityError "
    "ReadOnlySurfaceError PushResult PullResult PushFailureReason Repository repository "
    "repository_root has_repository RunLock LockHeld run_lock register_known_commands "
    "release_all_leases LEASE_TAKEN LEASE_HELD LEASE_NOT_TAKEN Store StoreKey "
    "StoreConflictError FilesystemStore note_no_restore_point set_raw_hold has_raw_hold "
    "DEFERRED_REPORT_SECONDS"
).split()


def test_repository_api_names_are_not_lint_hits() -> None:
    """The names athenaeum#3519 exports, and the methods of a repository handle. (The
    test named ``test_storage_api_names_are_not_lint_hits`` below covers ``storage.local``.)"""
    imports = "".join(f"from athenaeum.storage import {name}\n" for name in _WAVE_API_NAMES)
    assert scan_source(imports) == []
    # A handle's methods are called on a variable, where the lint matches by method name
    # (R2): none of them may be spelled like a ``Path`` method.
    from athenaeum.storage.backends.git import PullResult, PushResult, Repository

    methods = sorted(name for name in vars(Repository) if not name.startswith("_"))
    assert {"pull", "push", "commit_paths", "remove_paths", "lease", "head"} <= set(methods)
    assert not set(methods) & _R2_METHODS
    fields = set(PullResult.__dataclass_fields__) | set(PushResult.__dataclass_fields__)
    assert not fields & _R2_METHODS
    calls = "from athenaeum import storage\nrepo = storage.repository('.')\n" + "".join(
        f"repo.{name}()\n" for name in methods
    )
    calls += "lock = storage.run_lock('.')\nstorage.release_all_leases()\n"
    calls += "store = storage.open_facade(None, '.')\nstore.repository('x')\n"
    calls += "store.has_history('x')\nstore.release_all_leases()\n"
    assert scan_source(calls) == []


def test_r5_relative_import_from_a_package_resolves_inside_the_package() -> None:
    assert _rules("from . import store", module="schema", is_package=True) == []
    assert _rules("from .. import store", module="schema", is_package=True) == ["R5"]


def test_r6_fires_on_getattr_with_constant_io_name() -> None:
    assert _rules("import os\ngetattr(os, 'remove')") == ["R6"]
    assert _rules("getattr(p, 'read_text')") == ["R6"]
    assert _rules("getattr(p, 'name')") == []
    assert _rules("getattr(p, name)") == []


def test_r7_fires_on_lambda_and_module_local_function_targets() -> None:
    head = "from athenaeum.storage.local import handoff\n"
    assert _rules(head + "handoff('k').call(lambda p: p, HANDOFF_PATH)") == ["R7"]
    assert _rules(head + "def f(p): ...\nhandoff('k').call(f, HANDOFF_PATH)") == ["R7"]
    assert _rules(head + "def f(p): ...\nh = handoff('k')\nh.call(f, HANDOFF_PATH)") == ["R7"]
    assert _rules(head + "handoff('k').call(target=lambda p: p)") == ["R7"]
    assert _rules(head + "import vendor\nhandoff('k').call(vendor.run, HANDOFF_PATH)") == []
    assert _rules(head + "from vendor import run\nhandoff('k').call(run, HANDOFF_PATH)") == []
    assert _rules("def f(p): ...\nother.call(f)") == []


@pytest.mark.parametrize(
    "source",
    [
        "from athenaeum.request_context import Caller\nCaller.system('x')",
        "from athenaeum.request_context import RequestContext as RC\nRC.system('x')",
        "from athenaeum.request_context import acting_as\nacting_as(c)",
        "from athenaeum import request_context\nrequest_context.acting_as(c)",
        "from athenaeum import storage\nstorage.acting_as(c)",
    ],
)
def test_r8_fires_below_tier_7(source: str) -> None:
    assert _rules(source, tier=6) == ["R8"]
    assert _rules(source, tier=0) == ["R8"]
    assert _rules(source, tier=None) == ["R8"]


@pytest.mark.parametrize("tier", [7, 8])
def test_r8_allows_orchestration_and_surfaces(tier: int) -> None:
    source = (
        "from athenaeum.request_context import Caller, acting_as\nacting_as(Caller.system('x'))"
    )
    assert _rules(source, tier=tier) == []


def test_r8_ignores_other_system_attributes() -> None:
    assert _rules("import platform\nplatform.system()") == []
    assert _rules("from athenaeum.request_context import Caller\nCaller(principal='x')") == []


def test_a_clean_snippet_has_no_hits() -> None:
    source = (
        "from athenaeum.storage import local\n"
        "import json\n"
        "def f(store):\n"
        "    return json.loads(store.pages.read('a'))\n"
    )
    assert scan_source(source, storage_names=_STORAGE) == []


# --------------------------------------------------------------------------
# The real tree
# --------------------------------------------------------------------------


def test_storage_all_is_the_lazily_served_list() -> None:
    names = storage_all()
    assert "local" in names and "PageLocator" in names and "load_config" in names
    assert len(names) > 100


def test_every_module_has_a_tier() -> None:
    missing = sorted(set(modules()) - set(tier_map()))
    assert not missing, f"modules without a tier_map.txt line: {missing}"


def test_the_scan_covers_the_tree_and_skips_only_storage() -> None:
    names = set(modules())
    assert "config" in names and "librarian" in names and "request_context" in names
    assert not any(n == "storage" or n.startswith("storage.") for n in names)
    on_disk = {p for p in SRC.rglob("*.py") if p.relative_to(SRC).parts[0] != "storage"}
    assert on_disk == set(modules().values())


def test_the_scan_finds_hits_in_a_known_offender() -> None:
    """Control: a scan that is never red proves nothing.

    The offender is synthetic, so the control does not depend on which wave lanes have
    landed (it used to name ``librarian``, which the librarian lane, athenaeum#3272, cleans).
    The tree scan must still visit every module it reports on.
    """
    offender = (
        "import subprocess\n"
        "from pathlib import Path\n"
        "def f(p: Path) -> str:\n"
        "    subprocess.run(['git', 'status'])\n"
        "    return p.read_text()\n"
    )
    assert scan_source(offender), "a module that touches files and git must be a lint hit"
    assert set(scan_tree()) == set(modules()), "the tree scan must report on every module"


def test_hit_summary_adds_up() -> None:
    summary = hit_summary()
    assert summary["total"] == sum(summary["per_rule"].values())  # type: ignore[arg-type]
    assert summary["modules"] == len(modules())


def test_dir_view_api_names_are_not_lint_hits() -> None:
    """Lane code can call every public name of the directory view, the ``meta`` aliases
    and ``facade_for`` (athenaeum#3517): none of them is a name R2 lists."""
    source = """
from athenaeum import storage
from athenaeum.storage import (
    ANY, DirView, Stamp, WikiView, append_file, dir_view, facade_for, read_file,
    remove_file, wiki_view, write_file,
)

def use(root, knowledge_root, config):
    view = dir_view(root, external_roots=[root])
    view.root
    view.present()
    view.ensure_dir()
    view.ensure_dir("d")
    view.remove_empty_dir("d")
    view.pages.list("p/", hidden=True)
    view.pages.read("a.md")
    view.pages.meta("a.md")
    view.pages.put("a.md", b"x", expect=ANY)
    view.pages.delete("a.md", expect=ANY)
    view.schema.read("types.md")
    view.schema.list("sub/")
    view.files.read("_a.json", 10)
    view.files.meta("_a.json")
    view.files.stamp("_a.json")
    view.files.list("d/", recursive=False, pattern="*.jsonl")
    view.files.dirs("d")
    view.files.put("_a.json", b"x", expect=None, mode=0o644, modified=1.0)
    view.files.append("_a.jsonl", b"x", mode=0o644)
    view.files.delete("_a.json", expect=ANY)
    view.files.move("_a.json", "_b.json", overwrite=True)
    read_file(root / "f", max_bytes=None)
    write_file(root / "f", b"x", expect=ANY, mode=None)
    append_file(root / "f", b"x", mode=0o644)
    remove_file(root / "f")
    storage.wiki_view(root).present()
    store = facade_for(knowledge_root, config)
    store.meta(store.pages.ref("a.md"), field=None)
    store.pages.meta("a.md")
    store.queue.meta("_pending_merges.md", location=None)
    return isinstance(view, (DirView, WikiView)), Stamp
"""
    assert scan_source(source) == []


# --------------------------------------------------------------------------
# Ownership: every module with a hit has a lane (athenaeum#3464)
# --------------------------------------------------------------------------


def test_no_module_with_hits_is_unowned() -> None:
    """A module the lint flags must belong to a wave lane (or to ``legacy-removal``)."""
    lanes = _load_script("storage_wave_owners").read_module_lanes()
    unowned = sorted(name for name, hits in scan_tree().items() if hits and name not in lanes)
    assert not unowned, f"modules with hits that no wave issue claims: {unowned}"


def test_every_test_file_has_an_owner_and_no_in_tree_witness_package_remains() -> None:
    """The witness ledger lives in the separate ``athenaeum-witness`` distribution
    (athenaeum#3307), so no in-tree witness package is scanned and no
    in-tree test file for it remains."""
    owners = _load_script("storage_wave_owners")
    rows = owners.read_owners()
    assert owners.UNASSIGNED not in rows.values()
    on_disk = {path.relative_to(REPO).as_posix() for path in owners.test_files()}
    assert set(rows) == on_disk, (
        "owners.csv is stale; run scripts/storage_wave_owners.py "
        f"(missing: {sorted(on_disk - set(rows))[:5]}, extra: {sorted(set(rows) - on_disk)[:5]})"
    )
    old_name = "prompt" + "witness"
    assert not any(old_name in name for name in modules())
    assert not any(Path(t).name.startswith(f"test_{old_name}_") for t in rows)


def test_owners_csv_lanes_match_a_fresh_build() -> None:
    """``owners.csv`` is exactly what ``build_owners()`` derives now (athenaeum#3500).

    The file-set check above misses a stale lane: dropping a test from
    ``legacy_removal.txt`` or changing ``IMPORT_CONFIRMED_PREFIXES`` moves a file
    to another lane without adding or removing a row. ``build_owners()`` reads the
    committed ``module_lanes.csv`` and the test tree only, so this runs offline.
    """
    owners = _load_script("storage_wave_owners")
    rows = owners.build_owners()
    built = dict(rows)
    committed = owners.read_owners()
    moved = sorted(
        f"{test}: {committed.get(test)} -> {lane}"
        for test, lane in built.items()
        if committed.get(test) != lane
    )
    gone = sorted(set(committed) - set(built))
    assert not moved and not gone, (
        "owners.csv is stale; run scripts/storage_wave_owners.py "
        f"(lane differs: {moved[:5]}, no longer a test file: {gone[:5]})"
    )
    expected = owners.render_csv(
        ("owning_lane", "test_file"), [(lane, test) for test, lane in rows]
    )
    assert owners.OWNERS.read_text(encoding="utf-8") == expected, (
        "owners.csv has the right lanes but not the generated layout; "
        "run scripts/storage_wave_owners.py"
    )


@pytest.mark.parametrize("listed", sorted(_load_script("storage_wave_owners").read_legacy_tests()))
def test_dropping_a_legacy_removal_test_moves_its_lane(listed: str) -> None:
    """Each test ``legacy_removal.txt`` lists gets another lane without its line, so
    deleting that line without regenerating fails the check above (athenaeum#3500)."""
    owners = _load_script("storage_wave_owners")
    known = set(owners.all_modules())
    module_lanes = owners.read_module_lanes()
    legacy_tests = owners.read_legacy_tests()
    path = REPO / listed
    assert owners.owner_of(path, module_lanes, known, legacy_tests) == owners.LEGACY_LANE
    assert owners.read_owners()[listed] == owners.LEGACY_LANE
    without = owners.owner_of(path, module_lanes, known, legacy_tests - {listed})
    assert without != owners.LEGACY_LANE


# --------------------------------------------------------------------------
# The storage API's own names are not lint hits (athenaeum#3518)
# --------------------------------------------------------------------------

#: Public methods that already shared a name with the lint's R2 list before athenaeum#3518.
_GRANDFATHERED_R2_NAMES = frozenset({("Log", "read_text")})


def test_storage_api_names_are_not_lint_hits() -> None:
    """A lane calls these on a variable (``led.read_all()``), where the lint sees only the
    method name. A public method of a ``local`` class named like a Path method would be a hit
    in every lane that used it, so none may be (``glob`` became ``find``, ``read_text`` on a
    ledger became ``read_all``)."""
    import inspect

    from athenaeum.storage import local

    offenders: list[str] = []
    checked = 0
    for name in local.__all__:
        obj = getattr(local, name)
        if not inspect.isclass(obj):
            continue
        for attr, member in vars(obj).items():
            if attr.startswith("_") or not inspect.isfunction(member):
                continue
            checked += 1
            hits = scan_source(f"x.{attr}()\nx.{attr}(1)\nlocal_value.{attr}(a=1)")
            if hits and (name, attr) not in _GRANDFATHERED_R2_NAMES:
                offenders.append(f"{name}.{attr}: {[str(h) for h in hits]}")
    assert checked > 40, "the scan found almost no public methods; it is not looking"
    assert not offenders, offenders


def test_every_public_name_of_the_local_face_is_clean_in_every_call_shape() -> None:
    """Each name in ``local.__all__``, used the four ways a lane uses it, is not a hit."""
    from athenaeum.storage import local

    storage = storage_all() | {"local"}
    shapes = (
        "from athenaeum.storage import local\nlocal.{n}(a)\nlocal.{n}(a, b=1)",
        "from athenaeum.storage import local\nx = local.{n}",
        "from athenaeum.storage import local\ntry:\n    pass\nexcept local.{n}:\n    pass",
        "from athenaeum.storage.local import {n}\n{n}(a)\nvalue = {n}",
        "import athenaeum.storage.local as loc\nloc.{n}(a)",
    )
    offenders = []
    for name in local.__all__:
        for shape in shapes:
            hits = scan_source(shape.format(n=name), storage_names=storage)
            if hits:
                offenders.append(f"{name}: {[str(h) for h in hits]}")
    assert len(local.__all__) >= 60
    assert not offenders, offenders


def test_storage_api_name_scan_would_catch_a_path_method_name() -> None:
    assert [h.rule for h in scan_source("x.glob('*')")] == ["R2"]
    assert [h.rule for h in scan_source("local.ledger('a').read_text()")] == ["R2"]
    assert scan_source("store.vault.resolve(text)") == []  # the vault join, athenaeum#3524
    assert [h.rule for h in scan_source("vault.resolve()")] == ["R2"]
    assert scan_source("local.ledger('a').read_all()") == []
    assert scan_source("host.find('*/x')") == []


# --------------------------------------------------------------------------
# Structural rules the lint above does not express (moved from the deleted
# tests/test_open_store_sole_constructor.py and tests/test_route_for_guard.py,
# athenaeum#3225)
# --------------------------------------------------------------------------

#: Outside ``athenaeum.storage``, the one module allowed to build a ``FilesystemStore``
#: itself (a bare store over one off-corpus root, athenaeum#2614).
_STORE_CONSTRUCTOR_ALLOWED = frozenset({"off_corpus.py"})

#: The resolvers of ``storage.routes``; only ``storage/routing.py`` may call them
#: (athenaeum#3158). The last two were deleted by athenaeum#3173 and must not return.
_ROUTE_RESOLVER_FUNCS = frozenset(
    {
        "resolve_storage_routes",
        "resolve_excluded_fields_config",
        "resolve_excluded_read_mapping",
    }
)


def filesystem_store_constructions(source: str) -> list[int]:
    """Line numbers of every ``FilesystemStore(...)`` call in *source*."""
    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name == "FilesystemStore":
            lines.append(node.lineno)
    return lines


def _called_or_imported_names(tree: ast.AST) -> set[str]:
    """Names called, attribute-accessed or imported, so an aliased import is caught."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def test_the_store_construction_scanner_detects_a_construction() -> None:
    """Control: the scanner sees a direct and a qualified call, not a docstring."""
    source = (
        '"""FilesystemStore(root, {}) in a docstring is not a call."""\n'
        "from athenaeum.storage.filestore import FilesystemStore\n"
        "import athenaeum.storage.filestore as store_mod\n"
        "\n"
        "def build(root):\n"
        "    return FilesystemStore(root, {})\n"
        "\n"
        "def build_qualified(root):\n"
        "    return store_mod.FilesystemStore(root, {})\n"
    )
    assert filesystem_store_constructions(source) == [6, 9]
    assert filesystem_store_constructions("def f(s: FilesystemStore):\n    return s\n") == []


def test_open_store_is_the_only_door_to_a_filesystem_store() -> None:
    """A store built by hand with an empty surface map knows nothing about the configured
    surfaces, so every capability check against it answers for the default layout only
    (athenaeum#2614). Outside ``athenaeum.storage`` only ``off_corpus.py`` builds one."""
    offenders = {
        path.relative_to(SRC).as_posix(): hits
        for path in sorted(SRC.rglob("*.py"))
        if path.relative_to(SRC).parts[0] != "storage"
        and path.name not in _STORE_CONSTRUCTOR_ALLOWED
        and (hits := filesystem_store_constructions(path.read_text(encoding="utf-8")))
    }
    assert not offenders, (
        "construct stores through athenaeum.storage.open_store(config, knowledge_root), "
        f"not FilesystemStore(...): {offenders}"
    )
    routing = SRC / "storage" / "routing.py"
    assert len(filesystem_store_constructions(routing.read_text(encoding="utf-8"))) == 1


def test_storage_route_resolvers_are_called_only_from_the_resolver() -> None:
    """Any other module that calls ``resolve_storage_routes`` is a second reader of "where is
    this field stored"; it goes through ``storage.route_for`` instead (athenaeum#3158)."""
    resolver = SRC / "storage" / "routing.py"
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        if path == resolver:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if path.name == "config.py":
            # ``config`` offers the names ``storage_settings`` defines under their old
            # address (athenaeum#3342); that re-export import is not a second reader.
            # A call in ``config`` still counts.
            tree.body = [
                node
                for node in tree.body
                if not (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "athenaeum.storage_settings"
                )
            ]
        hit = sorted(_called_or_imported_names(tree) & _ROUTE_RESOLVER_FUNCS)
        if hit:
            offenders.append((path.name, hit))
    assert not offenders, offenders


def test_the_deleted_route_resolvers_and_default_table_are_gone() -> None:
    """athenaeum#3173: no public resolver and no built-in read mapping remain."""
    from athenaeum import config, pii

    assert not hasattr(config, "resolve_excluded_fields_config")
    assert not hasattr(config, "resolve_excluded_read_mapping")
    assert not hasattr(pii, "DEFAULT_EXCLUDED_READ_MAPPING")
