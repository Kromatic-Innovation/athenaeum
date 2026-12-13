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
