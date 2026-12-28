# SPDX-License-Identifier: Apache-2.0
"""Tests for ``scripts/replay_push_merge.py`` (athenaeum#3791).

The index is a synthetic FTS5 table with invented pages. The vector leg is
faked the way ``tests/test_push_relevance_floor.py`` fakes it: a stand-in for
``athenaeum.search.query_vector_index`` that honours the exclude set and
records the query text it was given.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import types
from pathlib import Path
from typing import Any

import pytest

import athenaeum.context as ctx
import athenaeum.search as search_mod
from athenaeum.recall_settings import (
    RECALL_HYBRID_FTS5_WEIGHT_DEFAULT,
    RECALL_HYBRID_GUARD_RANK_DEFAULT,
    RECALL_HYBRID_K_DEFAULT,
)

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "replay_push_merge.py"
_spec = importlib.util.spec_from_file_location("replay_push_merge", _SCRIPT)
assert _spec is not None and _spec.loader is not None
replay = importlib.util.module_from_spec(_spec)
sys.modules["replay_push_merge"] = replay
_spec.loader.exec_module(replay)

TERMS = ["zebrafish"]
_EXTRACT_TERMS = ctx._extract_terms  # before the autouse stub below replaces it
PROMPT = "tell me about zebrafish tanks"


def _build_index(cache: Path, pages: list[tuple[str, str, str]]) -> None:
    conn = sqlite3.connect(cache / "wiki-index.db")
    conn.execute(
        "CREATE VIRTUAL TABLE wiki USING fts5(filename, name, tags, aliases, "
        "description, audience UNINDEXED, type UNINDEXED, "
        'tokenize="porter unicode61")'
    )
    conn.executemany(
        "INSERT INTO wiki (filename, name, tags, aliases, description, audience, type) "
        "VALUES (?, ?, ?, '', ?, '|__access_open__|', 'reference')",
        [(fn, name, text, text) for fn, name, text in pages],
    )
    conn.commit()
    conn.close()


class FakeVector:
    """Stand-in for ``query_vector_index``: fixed ranked hits, exclude honoured."""

    def __init__(self, hits: list[tuple[str, str, float]]) -> None:
        self.hits = hits
        self.queries: list[str] = []

    def __call__(
        self, query: str, cache_dir: Any, *, n: int = 3, exclude: set[str] | None = None
    ) -> list[tuple[str, str, float]]:
        self.queries.append(query)
        return [h for h in self.hits if h[0] not in (exclude or set())][:n]


@pytest.fixture()
def fake_vector(monkeypatch: pytest.MonkeyPatch):
    def install(cache: Path, hits: list[tuple[str, str, float]]) -> FakeVector:
        fake = FakeVector(hits)
        (cache / "wiki-vectors").mkdir(exist_ok=True)
        monkeypatch.setattr(search_mod, "query_vector_index", fake)
        monkeypatch.setitem(sys.modules, "chromadb", types.ModuleType("chromadb"))
        return fake

    return install


@pytest.fixture(autouse=True)
def _no_llm_no_ambient_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the harness must not extract terms (no model call)")

    monkeypatch.setattr(ctx, "_extract_terms", boom)
    for name in (
        "ATHENAEUM_RECALL_PUSH_MIN_SCORE_FTS5",
        "ATHENAEUM_RECALL_MIN_SCORE_FTS5",
        "ATHENAEUM_RECALL_PUSH_MIN_SCORE_KEYWORD",
        "ATHENAEUM_RECALL_MIN_SCORE_KEYWORD",
        "ATHENAEUM_RECALL_PUSH_MIN_SCORE_VECTOR",
        "ATHENAEUM_RECALL_MIN_SCORE_VECTOR",
    ):
        monkeypatch.delenv(name, raising=False)


def _row(row_id: str = "r1", **kw: Any) -> Any:
    return replay.Row(
        row_id,
        kw.get("prompt", PROMPT),
        tuple(kw.get("terms", TERMS)),
        frozenset(kw.get("seen", ())),
        tuple(kw["delivered"]) if "delivered" in kw else None,
    )


def _eight_fts_pages(name_overrides: dict[str, str] | None = None) -> list[tuple[str, str, str]]:
    """Eight pages FTS5 ranks in order z1..z8 (more repeats = better rank)."""
    over = name_overrides or {}
    out = []
    for i in range(1, 9):
        out.append(
            (
                f"z{i}.md",
                over.get(f"z{i}.md", f"Zebrafish {i}"),
                " ".join(["zebrafish"] * (9 - i)),
            )
        )
    return out


# ---------------------------------------------------------------------------
# The baseline cuts a vector-only hit at the cap; the variant pushes it
# ---------------------------------------------------------------------------


def test_variant_pushes_vector_only_hit_the_baseline_cuts_at_the_cap(
    tmp_path: Path, fake_vector
) -> None:
    pages = _eight_fts_pages()
    pages.append(("v1.md", "Aquarium Chemistry", "water"))  # matches no term: vector-only
    _build_index(tmp_path, pages)
    fake_vector(tmp_path, [("v1.md", "Aquarium Chemistry", 0.10)])

    out = replay.replay_row(_row(), cache_dir=tmp_path, floors=None)

    assert out["baseline"]["pages"] == [f"z{i}.md" for i in range(1, 8)]
    assert "v1.md" not in out["baseline"]["pages"]  # FTS5 first, so the cap cut it
    assert out["variant"]["pages"][0] == "v1.md"  # vector rank 1 is guarded to the top
    assert len(out["variant"]["pages"]) == 7
    assert out["variant_only"] == ["v1.md"]
    assert out["baseline_only"] == ["z7.md"]
    assert out["baseline"]["vector_leg"] == out["variant"]["vector_leg"] == "vector"


def test_arms_query_the_vector_leg_differently(tmp_path: Path, fake_vector) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    fake = fake_vector(tmp_path, [("v1.md", "Vector Page", 0.2)])
    replay.replay_row(_row(terms=["zebrafish", "tank"]), cache_dir=tmp_path, floors=None)
    assert fake.queries == ["zebrafish tank", PROMPT]  # baseline joined terms, variant prompt


def test_fusion_is_called_with_the_shipped_hybrid_settings(
    tmp_path: Path, fake_vector, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert replay.FUSION_SETTINGS == {
        "k": RECALL_HYBRID_K_DEFAULT,
        "secondary_weight": RECALL_HYBRID_FTS5_WEIGHT_DEFAULT,
        "guard_rank": RECALL_HYBRID_GUARD_RANK_DEFAULT,
    }
    assert (RECALL_HYBRID_K_DEFAULT, RECALL_HYBRID_FTS5_WEIGHT_DEFAULT) == (60, 1.0)
    assert RECALL_HYBRID_GUARD_RANK_DEFAULT == 1
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [("v1.md", "Vector Page", 0.2)])
    calls: list[tuple[Any, Any, dict[str, Any]]] = []
    real = replay.reciprocal_rank_fusion

    def spy(primary: Any, secondary: Any, **kw: Any) -> Any:
        calls.append((primary, secondary, kw))
        return real(primary, secondary, **kw)

    monkeypatch.setattr(replay, "reciprocal_rank_fusion", spy)
    replay.replay_row(_row(), cache_dir=tmp_path, floors=None)
    assert len(calls) == 1
    primary, secondary, kw = calls[0]
    assert [h[0] for h in primary] == ["v1.md"]  # vector is primary
    assert secondary and all(h[0].startswith("z") for h in secondary)  # FTS5 secondary
    assert (kw["k"], kw["secondary_weight"], kw["guard_rank"]) == (60, 1.0, 1)


# ---------------------------------------------------------------------------
# Seen-list and token budget remove a page from both arms
# ---------------------------------------------------------------------------


def test_seen_page_is_removed_from_both_arms(tmp_path: Path, fake_vector) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [("z1.md", "Zebrafish 1", 0.1), ("v1.md", "Vector Page", 0.2)])
    out = replay.replay_row(_row(seen=["z1.md"]), cache_dir=tmp_path, floors=None)
    assert "z1.md" not in out["baseline"]["pages"]
    assert "z1.md" not in out["variant"]["pages"]
    assert "v1.md" in out["variant"]["pages"]


def test_token_budget_removes_an_oversized_page_from_both_arms(tmp_path: Path, fake_vector) -> None:
    # The bullet's description is clamped to 200 characters; the name is not.
    huge = "Zebrafish " + "x" * 6000  # about 1,500 tokens: alone over the 1,200 budget
    _build_index(tmp_path, _eight_fts_pages({"z2.md": huge}))
    fake_vector(tmp_path, [("z2.md", huge, 0.1)])
    out = replay.replay_row(_row(), cache_dir=tmp_path, floors=None)
    assert "z2.md" not in out["baseline"]["pages"]
    assert "z2.md" not in out["variant"]["pages"]
    assert "z1.md" in out["baseline"]["pages"] and "z3.md" in out["variant"]["pages"]
    for arm in ("baseline", "variant"):
        assert out[arm]["tokens"] <= replay.TOKEN_BUDGET


def test_floor_applies_to_both_arms(tmp_path: Path, fake_vector) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [("v1.md", "Vector Page", 0.9), ("v2.md", "Vector Two", 0.2)])
    out = replay.replay_row(_row(), cache_dir=tmp_path, floors={"fts5": None, "vector": 0.5})
    assert "v1.md" not in out["baseline"]["pages"] + out["variant"]["pages"]
    assert "v2.md" in out["variant"]["pages"]


def test_row_without_terms_pushes_nothing(tmp_path: Path, fake_vector) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [("v1.md", "Vector Page", 0.2)])
    out = replay.replay_row(_row(terms=[]), cache_dir=tmp_path, floors=None)
    assert out["baseline"] == {"pages": [], "tokens": 0, "vector_leg": "no-hits"}
    assert out["variant"] == {"pages": [], "tokens": 0, "vector_leg": "no-hits"}


def test_fts5_fallback_vector_leg_is_labelled(
    tmp_path: Path, fake_vector, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [("z1.md", "Zebrafish 1", -2.0)])
    monkeypatch.delitem(sys.modules, "chromadb", raising=False)  # chromadb "not installed"
    out = replay.replay_row(_row(), cache_dir=tmp_path, floors=None)
    assert out["variant"]["vector_leg"] == "fts5-fallback"


# ---------------------------------------------------------------------------
# Run, summary, input validation, output confinement
# ---------------------------------------------------------------------------


def _write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_run_writes_rows_and_summary_only_under_out(tmp_path: Path, fake_vector) -> None:
    cache = tmp_path / "index"
    cache.mkdir()
    pages = _eight_fts_pages()
    pages.append(("v1.md", "Aquarium Chemistry", "water"))
    _build_index(cache, pages)
    fake_vector(cache, [("v1.md", "Aquarium Chemistry", 0.10)])
    rows_file = tmp_path / "rows.jsonl"
    _write_rows(
        rows_file,
        [
            {
                "id": "a",
                "prompt": PROMPT,
                "terms": TERMS,
                "delivered": ["z1.md", "z2.md", "zzz-other.md", "v1.md"],
            },
            {"id": "b", "prompt": PROMPT, "terms": TERMS, "seen": ["z1.md"]},
        ],
    )
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    out_dir = tmp_path / "out"

    summary = replay.run(rows_file, cache, out_dir, floors=None)

    after = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    created = set(after) - set(before)
    assert created == {"out", "out/rows.jsonl", "out/summary.json"}
    assert set(before) <= set(after)

    result_rows = [json.loads(x) for x in (out_dir / "rows.jsonl").read_text().splitlines()]
    assert [r["id"] for r in result_rows] == ["a", "b"]
    assert PROMPT not in (out_dir / "rows.jsonl").read_text()  # no prompt text is written
    assert result_rows[0]["delivered_repushed_by_baseline"] == ["z1.md", "z2.md"]
    assert "delivered_repushed_by_baseline" not in result_rows[1]
    assert json.loads((out_dir / "summary.json").read_text()) == summary

    assert summary["rows"] == 2
    assert summary["delivered"]["pages"] == 4
    assert summary["delivered"]["pushed_again_by_baseline"] == 2
    assert summary["delivered"]["share_pushed_again_by_baseline"] == 0.5
    assert summary["pages_reached_by_one_arm_only"]["variant"] >= 1
    assert summary["mean_pages_per_push"]["baseline"] == 7.0
    assert summary["mean_tokens_per_push"]["baseline"] > 0
    assert summary["vector_leg_rows"]["variant"] == {"vector": 2}
    assert summary["settings"]["fusion"] == {"k": 60, "secondary_weight": 1.0, "guard_rank": 1}


def test_run_refuses_missing_vector_index_unless_allowed(tmp_path: Path) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    rows_file = tmp_path.parent / f"{tmp_path.name}-rows.jsonl"
    _write_rows(rows_file, [{"id": "a", "prompt": PROMPT, "terms": TERMS}])
    out = tmp_path.parent / f"{tmp_path.name}-out"
    with pytest.raises(ValueError, match="wiki-vectors"):
        replay.run(rows_file, tmp_path, out, floors=None)
    assert not out.exists()
    summary = replay.run(rows_file, tmp_path, out, floors=None, allow_missing_vector=True)
    assert summary["vector_index_present"] is False
    assert summary["vector_leg_rows"]["baseline"] == {"no-hits": 1}


def test_run_refuses_out_inside_the_index(tmp_path: Path, fake_vector) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [])
    rows_file = tmp_path.parent / f"{tmp_path.name}-rows.jsonl"
    _write_rows(rows_file, [{"id": "a", "prompt": PROMPT, "terms": TERMS}])
    with pytest.raises(ValueError, match="inside the search-index"):
        replay.run(rows_file, tmp_path, tmp_path / "out", floors=None)


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("not json", "line 1: not valid JSON"),
        ("[1]", "line 1: row must be a JSON object"),
        ('{"prompt": "p", "terms": []}', "'id'"),
        ('{"id": "a", "terms": []}', "'prompt'"),
        ('{"id": "a", "prompt": "p"}', "missing required field 'terms'"),
        ('{"id": "a", "prompt": "p", "terms": "x"}', "'terms' must be a list of strings"),
        ('{"id": "a", "prompt": "p", "terms": [], "seen": [1]}', "'seen'"),
    ],
)
def test_parse_rows_rejects_bad_rows(line: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        replay.parse_rows([line])


def test_parse_rows_rejects_duplicate_ids() -> None:
    row = '{"id": "a", "prompt": "p", "terms": []}'
    with pytest.raises(ValueError, match="duplicate id"):
        replay.parse_rows([row, row])


def test_cli_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rows_file = tmp_path / "rows.jsonl"
    rows_file.write_text("nope\n", encoding="utf-8")
    code = replay.main(
        ["--rows", str(rows_file), "--index", str(tmp_path / "idx"), "--out", str(tmp_path / "o")]
    )
    assert code == 2
    assert "replay_push_merge:" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# athenaeum#3838: id form, row builder, miss reasons, parent names
# ---------------------------------------------------------------------------


def test_delivered_page_in_the_index_and_not_seen_is_repushed_by_the_baseline(
    tmp_path: Path, fake_vector
) -> None:
    """Counter-example: only the id form or the seen list may keep a page out."""
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [])
    out = replay.replay_row(_row(delivered=["z3.md"]), cache_dir=tmp_path, floors=None)
    assert out["delivered_repushed_by_baseline"] == ["z3.md"]


def _diagnosed(tmp_path: Path, row: Any, floors: Any = None) -> dict[str, str]:
    out = replay.replay_row(row, cache_dir=tmp_path, floors=floors, diagnose=True)
    return out["delivered_miss_reasons"]


def test_miss_reason_excluded_by_seen(tmp_path: Path, fake_vector) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [])
    row = _row(seen=["z1.md"], delivered=["z1.md"])
    assert _diagnosed(tmp_path, row) == {"z1.md": "excluded_by_seen"}


def test_miss_reason_cut_by_cap(tmp_path: Path, fake_vector) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [])
    assert _diagnosed(tmp_path, _row(delivered=["z8.md"])) == {"z8.md": "cut_by_cap"}


def test_miss_reason_cut_by_budget(tmp_path: Path, fake_vector) -> None:
    huge = "Zebrafish " + "x" * 6000
    _build_index(tmp_path, _eight_fts_pages({"z2.md": huge}))
    fake_vector(tmp_path, [])
    assert _diagnosed(tmp_path, _row(delivered=["z2.md"])) == {"z2.md": "cut_by_budget"}


def test_miss_reason_below_floor(tmp_path: Path, fake_vector) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [("v1.md", "Vector Page", 0.9)])
    floors = {"fts5": None, "vector": 0.5}
    assert _diagnosed(tmp_path, _row(delivered=["v1.md"]), floors) == {"v1.md": "below_floor"}


def test_miss_reason_outside_window(tmp_path: Path, fake_vector) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    hits = [(f"v{i}.md", f"Vector {i}", 0.1 + i / 1000) for i in range(1, 21)]
    fake_vector(tmp_path, hits)
    assert ctx.CANDIDATE_WINDOW < 20
    assert _diagnosed(tmp_path, _row(delivered=["v20.md"])) == {"v20.md": "outside_window"}


def test_miss_reason_absent_from_index(tmp_path: Path, fake_vector) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [])
    assert _diagnosed(tmp_path, _row(delivered=["gone.md"])) == {"gone.md": "absent_from_index"}


def test_miss_reason_not_matched(tmp_path: Path, fake_vector) -> None:
    pages = [*_eight_fts_pages(), ("w1.md", "Water Notes", "water")]
    _build_index(tmp_path, pages)
    fake_vector(tmp_path, [])
    assert _diagnosed(tmp_path, _row(delivered=["w1.md"])) == {"w1.md": "not_matched"}


def test_row_without_terms_is_not_matched_not_absent(tmp_path: Path, fake_vector) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [])
    row = _row(terms=[], delivered=["z1.md"])
    assert _diagnosed(tmp_path, row) == {"z1.md": "not_matched"}


def test_miss_reasons_are_distinct_machine_readable_names() -> None:
    assert len(set(replay.MISS_REASONS)) == len(replay.MISS_REASONS) == 7
    assert set(replay.EXTRACTION_MISS_REASONS) == {"absent_from_index", "not_matched"}
    assert set(replay.RANKING_MISS_REASONS) == {
        "cut_by_budget",
        "cut_by_cap",
        "below_floor",
        "outside_window",
    }


def test_summary_counts_each_miss_reason_and_they_add_up(tmp_path: Path, fake_vector) -> None:
    cache = tmp_path / "index"
    cache.mkdir()
    _build_index(cache, [*_eight_fts_pages(), ("w1.md", "Water Notes", "water")])
    fake_vector(cache, [])
    rows_file = tmp_path / "rows.jsonl"
    _write_rows(
        rows_file,
        [
            {
                "id": "a",
                "prompt": "",
                "terms": TERMS,
                "seen": ["z1.md"],
                "delivered": ["z1.md", "z2.md", "w1.md", "gone.md"],
            },
            {"id": "b", "prompt": "", "terms": TERMS, "delivered": ["z8.md"]},
        ],
    )
    summary = replay.run(rows_file, cache, tmp_path / "out", floors=None, diagnose_misses=True)
    delivered = summary["delivered"]
    assert delivered["miss_reasons"] == {
        "excluded_by_seen": 1,
        "cut_by_budget": 0,
        "cut_by_cap": 1,
        "below_floor": 0,
        "outside_window": 0,
        "absent_from_index": 1,
        "not_matched": 1,
    }
    assert delivered["pushed_again_by_baseline"] == 1
    assert delivered["pushed_again_by_baseline"] + sum(delivered["miss_reasons"].values()) == 5
    on_disk = json.loads((tmp_path / "out" / "summary.json").read_text())
    assert on_disk["delivered"]["miss_reasons"] == delivered["miss_reasons"]


def test_summary_has_no_miss_reasons_unless_asked(tmp_path: Path, fake_vector) -> None:
    cache = tmp_path / "index"
    cache.mkdir()
    _build_index(cache, _eight_fts_pages())
    fake_vector(cache, [])
    rows_file = tmp_path / "rows.jsonl"
    _write_rows(rows_file, [{"id": "a", "prompt": "", "terms": TERMS, "delivered": ["z1.md"]}])
    summary = replay.run(rows_file, cache, tmp_path / "out", floors=None)
    assert "miss_reasons" not in summary["delivered"]
    rows = (tmp_path / "out" / "rows.jsonl").read_text()
    assert "delivered_miss_reasons" not in rows


def test_parent_names_are_replayed_only_with_a_wiki_root(
    tmp_path: Path, fake_vector, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build_index(tmp_path, _eight_fts_pages())
    fake_vector(tmp_path, [])

    def fake_parents(cands: list[Any], wiki_root: Path | None) -> None:
        if wiki_root is not None:
            for c in cands:
                c.parent_name = "Example Holdings"

    monkeypatch.setattr(ctx, "_resolve_parent_names", fake_parents)
    plain = replay.replay_row(_row(), cache_dir=tmp_path, floors=None)
    with_wiki = replay.replay_row(_row(), cache_dir=tmp_path, floors=None, wiki_root=tmp_path)
    assert with_wiki["baseline"]["tokens"] > plain["baseline"]["tokens"]


# --- row builder ------------------------------------------------------------

UID8 = "3f0ea402"
UID16 = "00112233445566ff"


def _ledger_index(cache: Path) -> None:
    _build_index(
        cache,
        [
            (f"{UID8}-ada-example.md", "Ada Example", "zebrafish"),
            (f"{UID16}-acme-sample.md", "Acme Sample", "zebrafish"),
            ("notes/field-guide.md", "Field Guide", "zebrafish"),
            ("plain-note.md", "Plain Note", "zebrafish"),
            ("cafebabe-one.md", "One", "zebrafish"),
            ("cafebabe-two.md", "Two", "zebrafish"),
        ],
    )


def _rec(session: str, ids: list[str], *, terms: Any = ("zebrafish",), **kw: Any) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "session_id": session,
        "source": "sidecar",
        "items": [{"id": i, "tier": "internal", "scope": "open", "token_cost": 5} for i in ids],
    }
    if terms is not None:
        rec["query_terms"] = list(terms)
    rec.update(kw)
    return rec


def test_builder_resolves_uid_filename_and_subdirectory_ids(tmp_path: Path) -> None:
    _ledger_index(tmp_path)
    resolver = replay.IdResolver(replay.read_index_filenames(tmp_path))
    ledger = [
        _rec("s1", [UID8, "notes/field-guide.md"]),
        _rec("s1", [UID16, "plain-note.md", "deadbeef"], terms=["tank", "water"]),
    ]
    rows, stats = replay.build_rows(ledger, resolver)
    assert [r["id"] for r in rows] == ["row-00001", "row-00002"]
    assert rows[0]["delivered"] == [f"{UID8}-ada-example.md", "notes/field-guide.md"]
    assert rows[0]["seen"] == []
    assert rows[0]["terms"] == ["zebrafish"]
    assert rows[0]["prompt"] == ""
    # A unique uid prefix (8 and 16 hex), a bare filename and a subdirectory
    # filename resolve; an id matching nothing is kept as given and counted.
    assert rows[1]["delivered"] == [f"{UID16}-acme-sample.md", "plain-note.md", "deadbeef"]
    assert rows[1]["seen"] == [f"{UID8}-ada-example.md", "notes/field-guide.md"]
    assert stats["id_resolution"]["delivered"] == {
        "filename": 2,
        "uid": 2,
        "unresolved": 1,
        "ambiguous": 0,
    }
    assert stats["id_resolution"]["seen"] == {
        "filename": 1,
        "uid": 1,
        "unresolved": 0,
        "ambiguous": 0,
    }
    assert stats["rows_built"] == 2


def test_builder_counts_ambiguous_ids_and_keeps_them(tmp_path: Path) -> None:
    _ledger_index(tmp_path)
    resolver = replay.IdResolver(replay.read_index_filenames(tmp_path))
    rows, stats = replay.build_rows([_rec("s1", ["cafebabe"])], resolver)
    assert rows[0]["delivered"] == ["cafebabe"]
    assert stats["id_resolution"]["delivered"]["ambiguous"] == 1


def test_builder_leaves_out_skip_rows_and_rows_without_terms_or_items(tmp_path: Path) -> None:
    _ledger_index(tmp_path)
    resolver = replay.IdResolver(replay.read_index_filenames(tmp_path))
    ledger = [
        _rec("s1", [UID8], skip_reason="harness_injected"),
        _rec("s1", [UID8], terms=None),
        _rec("s1", [], terms=["zebrafish"]),
        _rec("s1", [UID8]),
    ]
    rows, stats = replay.build_rows(ledger, resolver)
    assert len(rows) == 1
    assert stats["rows_left_out"] == {"skip_row": 1, "no_query_terms": 1, "no_items": 1}
    assert stats["ledger_rows"] == 4


def test_builder_seen_is_per_session_and_filtered_by_source(tmp_path: Path) -> None:
    _ledger_index(tmp_path)
    resolver = replay.IdResolver(replay.read_index_filenames(tmp_path))
    recall_row = _rec("s1", ["plain-note.md"], terms=None)
    del recall_row["source"]  # an explicit recall call writes no source
    ledger = [
        _rec("s1", [UID8]),
        recall_row,
        _rec("s2", [UID16]),
        _rec("s1", ["notes/field-guide.md"]),
    ]
    rows, _ = replay.build_rows(ledger, resolver)
    last = rows[-1]
    assert last["seen"] == [f"{UID8}-ada-example.md"]  # not the recall row, not session s2
    rows, _ = replay.build_rows(ledger, resolver, seen_sources={"sidecar", "recall"})
    assert rows[-1]["seen"] == [f"{UID8}-ada-example.md", "plain-note.md"]


def test_builder_limit_keeps_the_most_recent_rows_with_full_session_seen(tmp_path: Path) -> None:
    _ledger_index(tmp_path)
    resolver = replay.IdResolver(replay.read_index_filenames(tmp_path))
    ledger = [_rec("s1", [UID8]), _rec("s1", [UID16]), _rec("s1", ["plain-note.md"])]
    rows, stats = replay.build_rows(ledger, resolver, limit=1)
    assert len(rows) == 1
    assert rows[0]["delivered"] == ["plain-note.md"]
    assert rows[0]["seen"] == [f"{UID8}-ada-example.md", f"{UID16}-acme-sample.md"]
    assert stats["rows_left_out"]["older_than_limit"] == 2


def test_build_rows_cli_writes_valid_input_and_counts_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = tmp_path / "index"
    cache.mkdir()
    _ledger_index(cache)
    ledger = tmp_path / "_push_records.jsonl"
    ledger.write_text(
        json.dumps(_rec("s1", [UID8])) + "\n" + "{torn\n" + json.dumps(_rec("s1", [UID16])) + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "built" / "rows.jsonl"
    code = replay.main(
        ["build-rows", "--ledger", str(ledger), "--index", str(cache), "--out", str(out)]
    )
    assert code == 0
    rows = replay.parse_rows(out.read_text(encoding="utf-8").splitlines())
    assert [r.delivered for r in rows] == [
        (f"{UID8}-ada-example.md",),
        (f"{UID16}-acme-sample.md",),
    ]
    printed = json.loads(capsys.readouterr().out)
    assert printed["rows_built"] == 2
    assert "ada" not in json.dumps(printed)  # counts only


def test_build_rows_cli_reports_a_missing_ledger(tmp_path: Path) -> None:
    code = replay.main(
        [
            "build-rows",
            "--ledger",
            str(tmp_path / "none.jsonl"),
            "--index",
            str(tmp_path),
            "--out",
            str(tmp_path / "o.jsonl"),
        ]
    )
    assert code == 2


def test_uid_delivered_page_is_repushed_once_the_builder_resolved_it(
    tmp_path: Path, fake_vector
) -> None:
    """The point of the builder: a raw uid never matches, the built row does."""
    _ledger_index(tmp_path)
    fake_vector(tmp_path, [])
    resolver = replay.IdResolver(replay.read_index_filenames(tmp_path))
    rows, _ = replay.build_rows([_rec("s1", [UID8, "notes/field-guide.md"])], resolver)
    built = replay.parse_rows([json.dumps(rows[0])])[0]
    out = replay.replay_row(built, cache_dir=tmp_path, floors=None)
    assert sorted(out["delivered_repushed_by_baseline"]) == sorted(
        [f"{UID8}-ada-example.md", "notes/field-guide.md"]
    )
    raw = replay.Row("r", "", ("zebrafish",), frozenset(), (UID8,))
    unresolved = replay.replay_row(raw, cache_dir=tmp_path, floors=None)
    assert unresolved["delivered_repushed_by_baseline"] == []


# --- athenaeum#4048: run() takes ledger id forms, and the ledger round trip ---


def test_run_takes_uids_filenames_and_subdirectory_filenames_as_one_form(
    tmp_path: Path, fake_vector
) -> None:
    cache = tmp_path / "index"
    cache.mkdir()
    _ledger_index(cache)
    fake_vector(cache, [])
    rows_file = tmp_path / "rows.jsonl"
    _write_rows(
        rows_file,
        [
            {
                "id": "a",
                "prompt": PROMPT,
                "terms": TERMS,
                # a uid, a filename, a subdirectory filename, one page twice,
                # and a uid with no page
                "delivered": [
                    UID8,
                    "plain-note.md",
                    "notes/field-guide.md",
                    f"{UID8}-ada-example.md",
                    "deadbeef",
                ],
            },
            {
                "id": "b",
                "prompt": PROMPT,
                "terms": TERMS,
                "seen": [UID8, "plain-note.md", "notes/field-guide.md", "0badcafe"],
                "delivered": [UID8],
            },
        ],
    )

    summary = replay.run(rows_file, cache, tmp_path / "out", floors=None, diagnose_misses=True)

    text = (tmp_path / "out" / "rows.jsonl").read_text()
    first, second = [json.loads(x) for x in text.splitlines()]
    assert first["delivered_repushed_by_baseline"] == [
        f"{UID8}-ada-example.md",
        "plain-note.md",
        "notes/field-guide.md",
    ]
    assert first["delivered_unresolved"] == ["deadbeef"]
    assert first["delivered_miss_reasons"] == {"deadbeef": "absent_from_index"}
    for page in (f"{UID8}-ada-example.md", "plain-note.md", "notes/field-guide.md"):
        assert page not in second["baseline"]["pages"]
    assert second["delivered_miss_reasons"] == {f"{UID8}-ada-example.md": "excluded_by_seen"}
    assert second["delivered_unresolved"] == []
    assert summary["delivered"]["pages"] == 5
    assert summary["id_resolution"] == {
        "delivered": {"filename": 3, "uid": 2, "unresolved": 1, "ambiguous": 0},
        "seen": {"filename": 2, "uid": 1, "unresolved": 1, "ambiguous": 0},
    }
    written = text + (tmp_path / "out" / "summary.json").read_text()
    for private in (PROMPT, "Ada Example", "Field Guide"):  # no prompt or page text
        assert private not in written


def test_help_names_the_id_forms(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        replay.main(["--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "page uids, index filenames, or filenames with a subdirectory" in text


def test_a_live_push_replays_in_full_from_its_own_ledger_rows(
    tmp_path: Path, fake_vector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two turns of one session, pushed by the live code onto an unchanged
    index with default settings, are pushed again page for page."""
    cache = tmp_path / "index"
    cache.mkdir()
    pages = [(f"{i:08x}-page.md", f"Zebrafish {i}", "zebrafish " * (12 - i)) for i in range(1, 11)]
    pages.append(("notes/abcdef12-guide.md", "Guide", "zebrafish " * 12))
    _build_index(cache, pages)
    fake_vector(cache, [(pages[3][0], "Zebrafish 4", 0.1)])
    monkeypatch.setattr(ctx, "_extract_terms", _EXTRACT_TERMS)  # use_llm=False: no model
    monkeypatch.setenv("ATHENAEUM_PUSH_METRICS", "1")
    monkeypatch.setenv("ATHENAEUM_PUSH_RECORD_QUERY_TERMS", "1")
    delivered = []
    for _ in range(2):
        envelope = ctx.build_context_for_turn(
            PROMPT, "s1", cache_dir=cache, n=7, use_llm=False, search_backend="vector"
        )
        delivered.append([c["filename"] for c in envelope["candidates"]])
    assert len(delivered[0]) == 7 and delivered[1]

    (ledger,) = cache.rglob("*push_records*.jsonl")
    rows_file = tmp_path / "rows.jsonl"
    assert (
        replay.main(
            ["build-rows", "--ledger", str(ledger), "--index", str(cache), "--out", str(rows_file)]
        )
        == 0
    )
    summary = replay.run(rows_file, cache, tmp_path / "out", floors=None, diagnose_misses=True)

    assert summary["delivered"]["pages"] == len(delivered[0]) + len(delivered[1])
    assert summary["delivered"]["share_pushed_again_by_baseline"] == 1.0
