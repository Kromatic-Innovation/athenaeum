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


def _failures(current: set[path_params.Entry], baseline: list[path_params.Entry]) -> list[str]:
    base = set(baseline)
    return [f"new store-path parameter: {','.join(e)}" for e in sorted(current - base)] + [
        f"baseline line the census no longer finds: {','.join(e)}" for e in sorted(base - current)
    ]


def test_census_matches_baseline() -> None:
    failures = _failures(path_params.census(), path_params.read_baseline())
    assert not failures, (
        "\n".join(failures[:20]) + "\nA family deletes its baseline lines; regenerate with "
        "`python -m tests.storage_wave.path_params --write`"
    )


def test_baseline_is_sorted_unique_and_counts_the_census() -> None:
    rows = path_params.read_baseline()
    assert rows == sorted(set(rows)), "baseline must be sorted with no duplicate line"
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
    entries = path_params.legacy_census()
    assert entries == path_params.read_legacy_baseline(), (
        "the legacy seam grew or shrank; regenerate with "
        "`python -m tests.storage_wave.path_params --write-legacy`"
    )
    assert path_params.legacy_per_module(
        [
            ("a", "f", "legacy_path", 2),
            ("a", "g", "param:wiki_root", 1),
            ("b", "h", "legacy_path", 1),
        ]
    ) == {"a": 3, "b": 1}


def test_legacy_census_reads_a_tree_outside_storage(tmp_path: Path) -> None:
    src = _tree(tmp_path)
    (src / "fam.py").write_text(_LEGACY_SOURCE, encoding="utf-8")
    (src / "storage" / "inner.py").write_text(_LEGACY_SOURCE, encoding="utf-8")
    assert path_params.legacy_census(src) == [
        ("fam", "conv", "legacy_path", 2),
        ("fam", "conv", "param:wiki_root", 1),
    ]
