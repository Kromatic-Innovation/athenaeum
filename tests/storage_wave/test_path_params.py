# SPDX-License-Identifier: Apache-2.0
"""The store-path parameter ratchet (athenaeum#3898, plan athenaeum#3275).

The census lives in ``tests/storage_wave/path_params.py``. A new store-path
parameter outside ``storage/`` fails here; so does a baseline line the census no
longer finds, so a family issue deletes its lines and the baseline only shrinks.
Regenerate it with ``python -m tests.storage_wave.path_params --write``.
"""

from __future__ import annotations

from pathlib import Path

from tests.storage_wave import path_params


def _failures(
    current: set[path_params.Entry], baseline: list[path_params.Entry], *, strict: bool = True
) -> list[str]:
    return path_params.ratchet_failures(
        "store-path parameter",
        current,
        baseline,
        None,
        strict=strict,
    )


def _allowed() -> set[path_params.FunctionKey]:
    """Every ``(module, function)`` in any of the three committed baselines."""
    return path_params.baseline_functions(
        path_params.read_baseline(),
        path_params.read_legacy_baseline(),
        path_params.read_directory_baseline(),
    )


def test_census_matches_baseline() -> None:
    failures = path_params.ratchet_failures(
        "store-path parameter",
        path_params.census(),
        path_params.read_baseline(),
        None,
        strict=path_params.STRICT,
    )
    assert not failures, (
        "\n".join(failures[:20]) + "\nThe path census may only shrink; regenerate after a "
        "sweep with `python -m tests.storage_wave.path_params --write`"
    )


def test_path_census_and_its_baseline_are_empty() -> None:
    """athenaeum#3919: no function outside ``storage/`` takes a store-path parameter, and
    the baseline holds only its header, so none can return."""
    assert path_params.STRICT
    assert path_params.census() == set()
    assert path_params.read_baseline() == []


def test_baseline_is_sorted_unique_and_counts_the_census() -> None:
    rows = path_params.read_baseline()
    assert rows == sorted(set(rows)), "baseline must be sorted with no duplicate line"
    if path_params.STRICT:
        assert len(rows) == len(path_params.census())


def _tree(tmp_path: Path, extra: str = "") -> Path:
    src = tmp_path / "src"
    (src / "storage").mkdir(parents=True)
    (src / "storage" / "inner.py").write_text("def f(wiki_root): ...\n", encoding="utf-8")
    (src / "mod.py").write_text("def g(knowledge_root): ...\n" + extra, encoding="utf-8")
    return src


def test_census_skips_storage_and_finds_names(tmp_path: Path) -> None:
    assert path_params.census(_tree(tmp_path)) == {("mod", "g", "knowledge_root")}


def test_census_finds_a_parameter_passed_to_a_seam_call(tmp_path: Path) -> None:
    extra = (
        "class K:\n"
        "    def m(self, where, other):\n"
        "        return storage.dir_view(where, mode=1) or helper(other)\n"
    )
    assert path_params.census(_tree(tmp_path, extra)) == {
        ("mod", "g", "knowledge_root"),
        ("mod", "K.m", "where"),
    }


def test_negative_control_new_wiki_root_parameter_fails_the_ratchet(tmp_path: Path) -> None:
    src = _tree(tmp_path)
    baseline = sorted(path_params.census(src))
    assert _failures(path_params.census(src), baseline) == []
    (src / "newmod.py").write_text("def added(wiki_root): ...\n", encoding="utf-8")
    failures = _failures(path_params.census(src), baseline)
    assert failures == ["new store-path parameter: newmod,added,wiki_root"]


def test_negative_control_stale_baseline_line_fails_the_ratchet(tmp_path: Path) -> None:
    src = _tree(tmp_path)
    baseline = [*sorted(path_params.census(src)), ("gone", "h", "raw_root")]
    failures = _failures(path_params.census(src), baseline)
    assert failures == ["baseline line the census no longer finds: gone,h,raw_root"]


def test_closure_passing_an_outer_parameter_counts_on_the_outer_function() -> None:
    source = (
        "def outer(where, other):\n"
        "    def inner():\n"
        "        return dir_view(where)\n"
        "    return inner, (lambda: wiki_view(other)), other\n"
    )
    assert path_params.scan_source(source, "m") == {
        ("m", "outer", "where"),
        ("m", "outer", "other"),
    }


def test_closure_whose_own_name_shadows_the_outer_parameter_does_not_count() -> None:
    source = (
        "def outer(where, a, b, c):\n"
        "    def by_param(where):\n"
        "        return dir_view(where)\n"
        "    def by_local():\n"
        "        a = make()\n"
        "        return dir_view(a)\n"
        "    def by_nonlocal():\n"
        "        nonlocal b\n"
        "        return dir_view(b)\n"
        "    return by_param, by_local, by_nonlocal, (lambda c: facade_for(c))\n"
    )
    assert path_params.scan_source(source, "m") == {
        ("m", "outer", "b"),
        ("m", "outer.by_param", "where"),
    }


# -- the legacy census (athenaeum#3940) ----------------------------------------------

_LEGACY_SOURCE = (
    "from athenaeum import storage\n"
    "def conv(store: storage.StoreArg, *, wiki_root: storage.LegacyWikiRoot = None):\n"
    "    r = storage.merge_legacy(store, wiki_root=wiki_root)\n"
    "    return storage.legacy_path(r, 'wiki_root'), legacy_path(r, 'raw_root')\n"
    "def plain(wiki_root): ...\n"
)


def test_marker_annotated_parameter_is_in_the_legacy_census_not_the_main_one() -> None:
    """AC10: a ``Legacy*Root`` parameter leaves the census; a plain one still counts."""
    assert path_params.scan_source(_LEGACY_SOURCE, "m") == {("m", "plain", "wiki_root")}
    assert path_params.scan_legacy_source(_LEGACY_SOURCE, "m") == {
        ("m", "conv", "param:wiki_root"): 1,
        ("m", "conv", "legacy_path"): 2,
    }


def test_negative_control_plain_wiki_root_still_fails_the_main_ratchet(tmp_path: Path) -> None:
    src = _tree(tmp_path)
    baseline = sorted(path_params.census(src))
    (src / "fam.py").write_text(_LEGACY_SOURCE, encoding="utf-8")
    assert _failures(path_params.census(src), baseline) == [
        "new store-path parameter: fam,plain,wiki_root"
    ]


def test_legacy_census_is_totalled_per_module_and_matches_its_baseline() -> None:
    failures = path_params.ratchet_failures(
        "legacy seam item",
        path_params.legacy_census(),
        path_params.read_legacy_baseline(),
        None,
        strict=path_params.STRICT,
        counted=True,
    )
    assert not failures, (
        "\n".join(failures[:20]) + "\nthe legacy seam grew; regenerate after a sweep with "
        "`python -m tests.storage_wave.path_params --write-legacy`"
    )
    rows = path_params.read_legacy_baseline()
    assert rows == sorted(set(rows)), "legacy baseline must be sorted with no duplicate line"
    assert path_params.legacy_per_module(
        [
            ("a", "f", "legacy_path", 2),
            ("a", "g", "param:wiki_root", 1),
            ("b", "h", "legacy_path", 1),
        ]
    ) == {"a": 3, "b": 1}


def test_legacy_census_and_its_baseline_are_empty() -> None:
    """athenaeum#3919: no module outside ``storage/`` keeps a ``Legacy*Root`` keyword or
    calls ``legacy_path``, and the baseline holds only its header, so neither can return."""
    assert path_params.legacy_census() == []
    assert path_params.read_legacy_baseline() == []


def test_legacy_census_reads_a_tree_outside_storage(tmp_path: Path) -> None:
    src = _tree(tmp_path)
    (src / "fam.py").write_text(_LEGACY_SOURCE, encoding="utf-8")
    (src / "storage" / "inner.py").write_text(_LEGACY_SOURCE, encoding="utf-8")
    assert path_params.legacy_census(src) == [
        ("fam", "conv", "legacy_path", 2),
        ("fam", "conv", "param:wiki_root", 1),
    ]


# -- the seam call's path argument (athenaeum#3919, plan section 2.4) ------------------


def test_only_the_path_argument_of_a_seam_call_counts() -> None:
    """``facade_for(root, config)`` passes a path and a config: only the path counts."""
    source = (
        "def f(root, config):\n"
        "    return facade_for(root, config)\n"
        "def g(root, config):\n"
        "    return content_reader_for(config=config, knowledge_root=root)\n"
        "def h(where, mode):\n"
        "    return dir_view(where, mode=mode), wiki_view(wiki_root=where)\n"
        "def i(path, other):\n"
        "    return store.ref_for_path(path), ref_for_path(path=other)\n"
    )
    assert path_params.scan_source(source, "m") == {
        ("m", "f", "root"),
        ("m", "g", "root"),
        ("m", "h", "where"),
        ("m", "i", "path"),
        ("m", "i", "other"),
    }


def test_negative_control_a_config_in_the_path_position_still_counts() -> None:
    """The fix is positional, not by name: whatever is passed as the path counts."""
    source = "def f(config):\n    return facade_for(config)\n"
    assert path_params.scan_source(source, "m") == {("m", "f", "config")}


def test_a_starred_argument_that_may_hold_the_path_counts() -> None:
    source = (
        "def f(args, kw, config):\n"
        "    return dir_view(*args), facade_for(**kw), facade_for(root(), *config)\n"
    )
    assert path_params.scan_source(source, "m") == {("m", "f", "args"), ("m", "f", "kw")}


# -- the folder census and the relaxed ratchet (athenaeum#3919) ------------------------

_FOLDER_SOURCE = (
    "TOP = STORE.directory()\n"
    "def conv(store):\n"
    "    def inner():\n"
    "        return store.directory('raw')\n"
    "    return store.directory('wiki'), store.directory(), inner\n"
    "class K:\n"
    "    def m(self, store):\n"
    "        return store.directory('wiki', location='excluded')\n"
)


def test_folder_census_counts_directory_calls_per_function() -> None:
    assert path_params.scan_directory_source(_FOLDER_SOURCE, "m") == {
        ("m", "<module>"): 1,
        ("m", "conv"): 2,
        ("m", "conv.inner"): 1,
        ("m", "K.m"): 1,
    }


def test_folder_census_reads_a_tree_outside_storage(tmp_path: Path) -> None:
    src = _tree(tmp_path)
    (src / "fam.py").write_text(_FOLDER_SOURCE, encoding="utf-8")
    (src / "storage" / "inner.py").write_text(_FOLDER_SOURCE, encoding="utf-8")
    assert path_params.directory_census(src) == [
        ("fam", "<module>", 1),
        ("fam", "K.m", 1),
        ("fam", "conv", 2),
        ("fam", "conv.inner", 1),
    ]


def test_folder_census_matches_its_baseline() -> None:
    failures = path_params.ratchet_failures(
        "folder call",
        path_params.directory_census(),
        path_params.read_directory_baseline(),
        _allowed(),
        strict=path_params.STRICT,
    )
    assert not failures, (
        "\n".join(failures[:20]) + "\nA function new to every baseline may not ask the store "
        "for a folder; read and write through the store instead"
    )
    rows = path_params.read_directory_baseline()
    assert rows == sorted(set(rows)), "folder baseline must be sorted with no duplicate line"


def test_render_and_read_of_the_folder_baseline_round_trip(tmp_path: Path) -> None:
    rows = [("a", "f", 2), ("b", "<module>", 1)]
    target = tmp_path / "b.csv"
    target.write_text(path_params.render_directory(rows), encoding="utf-8")
    assert path_params.read_directory_baseline(target) == sorted(rows)


_CONVERTED = (
    "def conv(store):\n"
    "    return store.directory('wiki'), store.directory('raw')\n"
    "def moved(wiki_root):\n"
    "    return wiki_root\n"
)


def test_relaxed_a_legacy_path_call_may_become_a_folder_call() -> None:
    """The folder census may grow in a function another baseline already lists."""
    legacy = [("m", "conv", "legacy_path", 2), ("m", "moved", "param:wiki_root", 1)]
    allowed = path_params.baseline_functions([], legacy, [])
    folders = path_params.scan_directory_source(_CONVERTED, "m")
    current = sorted((*k, n) for k, n in folders.items())
    assert path_params.ratchet_failures("folder call", current, [], allowed, strict=False) == []
    assert path_params.ratchet_failures(
        "legacy", [], legacy, None, strict=False, counted=True
    ) == []


def test_negative_control_relaxed_the_census_trap_still_fails() -> None:
    """Dropping a ``Legacy*Root`` annotation but keeping the name is a new path row."""
    params = path_params.scan_source(_CONVERTED, "m")
    assert params == {("m", "moved", "wiki_root")}
    assert path_params.ratchet_failures("p", params, [], None, strict=False) == [
        "new p: m,moved,wiki_root"
    ]


def test_relaxed_a_legacy_count_may_fall_but_not_rise() -> None:
    baseline = [("m", "conv", "legacy_path", 2)]
    fell = [("m", "conv", "legacy_path", 1)]
    rose = [("m", "conv", "legacy_path", 3)]
    added = [("m", "conv", "legacy_path", 2), ("m", "conv", "param:wiki_root", 1)]
    check = path_params.ratchet_failures
    assert check("l", fell, baseline, None, strict=False, counted=True) == []
    assert check("l", rose, baseline, None, strict=False, counted=True) == [
        "new l: m,conv,legacy_path,3"
    ]
    assert check("l", added, baseline, None, strict=False, counted=True) == [
        "new l: m,conv,param:wiki_root,1"
    ]


def test_negative_control_relaxed_a_function_new_to_every_baseline_fails() -> None:
    allowed = path_params.baseline_functions([("m", "conv", "legacy_path", 2)])
    current = [("m", "conv", 2), ("m", "fresh", 1)]
    assert path_params.ratchet_failures("folder call", current, [], allowed, strict=False) == [
        "new folder call: m,fresh,1"
    ]
    assert path_params.ratchet_failures(
        "store-path parameter", {("m", "fresh", "wiki_root")}, [], allowed, strict=False
    ) == ["new store-path parameter: m,fresh,wiki_root"]


def test_negative_control_relaxed_a_module_level_call_is_keyed_under_module() -> None:
    current = [("m", "<module>", 1)]
    other_module = path_params.baseline_functions([("n", "<module>", "legacy_path", 1)])
    assert path_params.ratchet_failures("f", current, [], other_module, strict=False) == [
        "new f: m,<module>,1"
    ]
    same = path_params.baseline_functions([("m", "<module>", "legacy_path", 1)])
    assert path_params.ratchet_failures("f", current, [], same, strict=False) == []


def test_strict_mode_fails_on_any_difference_relaxed_mode_only_on_new_functions() -> None:
    baseline = [("m", "conv", 2), ("m", "gone", 1)]
    current = [("m", "conv", 3)]
    allowed = path_params.baseline_functions(baseline)
    assert path_params.ratchet_failures("f", current, baseline, allowed, strict=False) == []
    assert path_params.ratchet_failures("f", current, baseline, allowed, strict=True) == [
        "new f: m,conv,3",
        "baseline line the census no longer finds: m,conv,2",
        "baseline line the census no longer finds: m,gone,1",
    ]


def test_relaxed_stale_baseline_line_passes(tmp_path: Path) -> None:
    src = _tree(tmp_path)
    baseline = [*sorted(path_params.census(src)), ("gone", "h", "raw_root")]
    assert _failures(path_params.census(src), baseline, strict=False) == []


# -- the transition census (athenaeum#3919) ---------------------------------------------

_TRANSITION_SOURCE = (
    "from athenaeum import storage\n"
    "from athenaeum.storage import as_store\n"
    "from athenaeum.storage.transition import StoreArg\n"
    "def conv(store: StoreArg, other: 'storage.StoreArg | None' = None, *, n: int = 0):\n"
    "    s = as_store(store)\n"
    "    r = storage.resolve_store_arg(other, 'wiki_root')\n"
    "    def inner(x: storage.StoreArg):\n"
    "        return storage.as_store(x)\n"
    "    return s, r, inner\n"
    "class C:\n"
    "    def m(self, store: StoreArg) -> None:\n"
    "        as_store(store)\n"
    "        as_store(store)\n"
    "top = as_store('/x')\n"
)


def test_transition_census_counts_storearg_parameters_and_transitional_calls() -> None:
    assert path_params.scan_transition_source(_TRANSITION_SOURCE, "m") == {
        ("m", "conv", "param:store"): 1,
        ("m", "conv", "param:other"): 1,
        ("m", "conv", "as_store"): 1,
        ("m", "conv", "resolve_store_arg"): 1,
        ("m", "conv.inner", "param:x"): 1,
        ("m", "conv.inner", "as_store"): 1,
        ("m", "C.m", "param:store"): 1,
        ("m", "C.m", "as_store"): 2,
        ("m", "<module>", "as_store"): 1,
    }


def test_transition_census_matches_its_baseline_and_only_shrinks() -> None:
    """No function outside ``storage/`` gains a ``StoreArg`` parameter or a transitional
    call: the census is the measured target for narrowing ``StoreArg`` to a store."""
    failures = path_params.ratchet_failures(
        "transition seam item",
        path_params.transition_census(),
        path_params.read_transition_baseline(),
        None,
        strict=path_params.STRICT,
        counted=True,
    )
    assert not failures, (
        "\n".join(failures[:20]) + "\nthe transition census changed; a new StoreArg "
        "parameter or as_store / resolve_store_arg call takes a store instead. After a "
        "conversion, regenerate with `python -m tests.storage_wave.path_params "
        "--write-transition`"
    )
    rows = path_params.read_transition_baseline()
    assert rows == sorted(set(rows)), "transition baseline must be sorted with no duplicate line"


def test_negative_control_a_new_transitional_call_is_found(tmp_path: Path) -> None:
    src = _tree(tmp_path)
    baseline = path_params.transition_census(src)
    (src / "fam.py").write_text(_TRANSITION_SOURCE, encoding="utf-8")
    (src / "storage" / "inside.py").write_text(_TRANSITION_SOURCE, encoding="utf-8")
    failures = path_params.ratchet_failures(
        "t", path_params.transition_census(src), baseline, None, strict=False, counted=True
    )
    assert "new t: fam,conv,param:store,1" in failures
    assert not any("inside" in f for f in failures)


# -- the ref_for_path lint (athenaeum#3919) --------------------------------------------

#: Calls of ``ref_for_path`` outside ``storage/`` still allowed, as ``(module, function)``.
#: Empty: code outside ``storage/`` names store content by a store and a name.
REF_FOR_PATH_ALLOWED: frozenset[path_params.FunctionKey] = frozenset()


def _ref_for_path_calls(src: Path = path_params.SRC) -> set[path_params.FunctionKey]:
    found: set[path_params.FunctionKey] = set()
    for path in sorted(src.rglob("*.py")):
        if path.relative_to(src).parts[0] == "storage":
            continue
        module = path_params._module_name(path, src)
        source = path.read_text(encoding="utf-8")
        found.update((module, f) for f in path_params._count_calls(source, "ref_for_path"))
    return found


def test_no_module_outside_storage_calls_ref_for_path() -> None:
    """A path names store content only inside ``storage/``; a new call fails here."""
    assert _ref_for_path_calls() == REF_FOR_PATH_ALLOWED


def test_negative_control_a_new_ref_for_path_call_is_found(tmp_path: Path) -> None:
    src = _tree(tmp_path, "def h(store, p):\n    return store.ref_for_path(p)\n")
    (src / "storage" / "ok.py").write_text(
        "def i(store, p):\n    return store.ref_for_path(p)\n", encoding="utf-8"
    )
    assert _ref_for_path_calls(src) == {("mod", "h")}
