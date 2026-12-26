# SPDX-License-Identifier: Apache-2.0
"""athenaeum#4190: existing page names are embedded once, not for every new name.

The embedder is a counting stub; no real model is loaded.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum import librarian, search, storage, stuck_ledger
from athenaeum.corrections import run_correction_phase
from athenaeum.doctor import check_name_comparison
from athenaeum.entity_resolution import (
    Ambiguous,
    Match,
    NoMatch,
    SubjectPage,
    _cosine,
    _near_threshold,
    resolve_same_subject,
)
from athenaeum.librarian import (
    EXIT_GRACEFUL_PARTIAL,
    EXIT_LIBRARIAN_REFUSAL,
    _clear_model_waits,
    _create_name_texts,
    _model_waits,
    _record_model_wait,
    _record_stuck_failure,
    _release_name_check_holds,
    _zero_yield_tripped,
    run,
)
from athenaeum.models import ClassifiedEntity
from athenaeum.name_collisions import queue_uncompared_names
from athenaeum.name_embeddings import (
    KIND,
    NameCheckStopped,
    NameVectorCache,
    embedder_installed,
)
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.person_registry import PersonRegistry
from athenaeum.request_context import RequestContext
from athenaeum.storage import local
from athenaeum.tiers import (
    CreateNameAmbiguousError,
    CreateNameCollisionError,
    validate_create_name,
)
from tests.store_support import wiki_index

EXISTING = ["Alpha Person", "Beta Person", "Gamma Person"]


def _vector(text: str) -> list[float]:
    """A deterministic vector per text; unrelated texts score near zero."""
    digest = hashlib.sha256(text.encode()).digest()
    return [(b - 127.5) / 100 for b in digest]


def _lists(vectors: Any) -> list[list[float]]:
    """The cache answers with float arrays; compare their values."""
    return [list(v) for v in vectors]


class Embedder:
    """Counts every text embedded; *same* maps a text onto another's vector."""

    def __init__(self, same: dict[str, str] | None = None) -> None:
        self.seen: Counter[str] = Counter()
        self.same = same or {}

    def __call__(self, texts: list[str]) -> list[list[float]]:
        self.seen.update(texts)
        return [_vector(self.same.get(t, t)) for t in texts]


def _stored(
    cache_dir: Path, *, embedder_id: str | None = "stub-1", **kwargs: Any
) -> NameVectorCache:
    return NameVectorCache(
        connect=partial(local.sqlite, KIND, cache_dir=cache_dir, busy_timeout_ms=200),
        set_aside=partial(local.sqlite_set_aside, KIND, cache_dir=cache_dir),
        embedder_id=embedder_id,
        **kwargs,
    )


def _query(cache_dir: Path, sql: str) -> list[Any]:
    conn = sqlite3.connect(cache_dir / "name-embeddings.sqlite")
    try:
        with conn:
            return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _rows(cache_dir: Path) -> int:
    return _query(cache_dir, "SELECT COUNT(*) FROM name_vec")[0][0]


def _write_page(wiki: Path, uid: str, name: str) -> None:
    wiki.mkdir(parents=True, exist_ok=True)
    (wiki / f"{uid}.md").write_text(
        f"---\nuid: {uid}\nname: {name}\ntype: person\n---\n\nBody.\n", encoding="utf-8"
    )


def _wiki(tmp_path: Path, names: list[str] = EXISTING) -> Path:
    wiki = tmp_path / "wiki"
    for i, name in enumerate(names):
        _write_page(wiki, f"uid{i:05d}", name)
    return wiki


def _client(reply: str = "NO_MATCH") -> MagicMock:
    client = MagicMock()
    response = MagicMock()
    response.content = [MagicMock(text=reply)]
    client.messages.create.return_value = response
    return client


def _check(index: Any, name: str, client: Any) -> str:
    try:
        validate_create_name(name, {}, index=index, entity_type="person", client=client)
    except CreateNameCollisionError as exc:
        return f"match {exc.existing_uid}"
    except CreateNameAmbiguousError as exc:
        return f"ambiguous {sorted(exc.candidate_uids)}"
    return "no_match"


@pytest.fixture
def embed(monkeypatch: pytest.MonkeyPatch) -> Embedder:
    stub = Embedder()
    monkeypatch.setattr("athenaeum.entity_resolution.embed_texts", stub)
    return stub


class TestOncePerRun:
    def test_two_new_names_embed_each_existing_name_once(
        self, tmp_path: Path, content_reader, embed: Embedder
    ) -> None:
        index = wiki_index(_wiki(tmp_path), reader=content_reader)
        _check(index, "Delta Person", _client())
        _check(index, "Epsilon Person", _client())
        assert {n: embed.seen[n.casefold()] for n in EXISTING} == dict.fromkeys(EXISTING, 1)
        # N names against P pages: N + P embeddings.
        assert sum(embed.seen.values()) == 2 + len(EXISTING)

    def test_an_added_page_is_embedded_on_the_next_check(
        self, tmp_path: Path, content_reader, embed: Embedder
    ) -> None:
        wiki = _wiki(tmp_path)
        cache_dir = tmp_path / "cache"
        index = wiki_index(wiki, reader=content_reader)
        index.name_vectors = _stored(cache_dir)
        _check(index, "Delta Person", _client())
        _write_page(wiki, "uid00099", "Zeta Person")
        _write_page(wiki, "uid00000", "Alpha Renamed")
        embed.seen.clear()

        later = wiki_index(wiki, reader=content_reader)
        later.name_vectors = _stored(cache_dir)
        _check(later, "Delta Person", _client())

        assert embed.seen == Counter(["zeta person", "alpha renamed"])

    def test_a_different_embedder_reuses_nothing(self) -> None:
        cache = NameVectorCache()
        first, second = Embedder(), Embedder()
        cache.embedder(first)(["a"])
        cache.embedder(second)(["a"])
        assert second.seen["a"] == 1

    def test_no_vectors_is_not_remembered(self) -> None:
        cache = NameVectorCache()
        answers: list[Any] = [None, [[1.0]]]

        def flaky(texts: list[str]) -> Any:
            return answers.pop(0)

        cached = cache.embedder(flaky)
        assert cached(["a"]) is None
        assert _lists(cached(["a"])) == [[1.0]]


class TestStored:
    def test_a_second_run_embeds_nothing_again(self, tmp_path: Path) -> None:
        texts = ["a", "b", "c"]
        first = _stored(tmp_path).embedder(Embedder())(texts)
        again = Embedder()
        assert _stored(tmp_path).embedder(again)(texts) == first
        assert not again.seen

    def test_an_embedder_change_discards_the_stored_vectors(self, tmp_path: Path) -> None:
        _stored(tmp_path).embedder(Embedder())(["a", "b"])
        changed = Embedder()
        _stored(tmp_path, embedder_id="stub-2").embedder(changed)(["a"])
        assert changed.seen == Counter(["a"])
        assert _rows(tmp_path) == 1

    def test_four_byte_model_output_is_stored_in_four_bytes(self, tmp_path: Path) -> None:
        def model(texts: list[str]) -> list[list[float]]:
            return [[0.5, 0.25] for _ in texts]

        _stored(tmp_path).embedder(model)(["a"])
        conn = sqlite3.connect(tmp_path / "name-embeddings.sqlite")
        try:
            assert conn.execute("SELECT length(vec) FROM name_vec").fetchone() == (8,)
        finally:
            conn.close()
        assert _lists(_stored(tmp_path).embedder(model)(["a"])) == [[0.5, 0.25]]

    def test_a_substituted_default_embedder_is_never_stored(self, tmp_path: Path) -> None:
        _stored(tmp_path, embedder_id=None).embedder(Embedder())(["a"])
        assert not (tmp_path / "name-embeddings.sqlite").exists()

    def test_a_damaged_file_is_rebuilt(self, tmp_path: Path) -> None:
        path = tmp_path / "name-embeddings.sqlite"
        path.write_bytes(b"this is not a database" * 100)
        assert _lists(_stored(tmp_path).embedder(Embedder())(["a"])) == [_vector("a")]
        assert _rows(tmp_path) == 1

    def test_a_truncated_vector_is_embedded_again(self, tmp_path: Path) -> None:
        _stored(tmp_path).embedder(Embedder())(["a"])
        conn = sqlite3.connect(tmp_path / "name-embeddings.sqlite")
        conn.execute("UPDATE name_vec SET vec = substr(vec, 1, 9)")
        conn.commit()
        conn.close()
        again = Embedder()
        assert _lists(_stored(tmp_path).embedder(again)(["a"])) == [_vector("a")]
        assert again.seen["a"] == 1

    def test_a_locked_file_does_not_fail_the_check(self, tmp_path: Path) -> None:
        _stored(tmp_path).embedder(Embedder())(["a"])
        holder = sqlite3.connect(tmp_path / "name-embeddings.sqlite")
        holder.execute("BEGIN EXCLUSIVE")
        try:
            got = _stored(tmp_path).embedder(Embedder())(["a", "b"])
        finally:
            holder.close()
        assert _lists(got) == [_vector("a"), _vector("b")]
        assert _rows(tmp_path) == 1

    def test_two_writers_at_once(self, tmp_path: Path) -> None:
        texts = [f"name {i}" for i in range(1200)]
        results: list[Any] = []

        def write() -> None:
            results.append(_lists(_stored(tmp_path).embedder(Embedder())(texts)))

        threads = [threading.Thread(target=write) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results == [[_vector(t) for t in texts]] * 2
        assert _rows(tmp_path) == len(texts)

    def test_the_size_bound_drops_old_rows_and_keeps_current_ones(self, tmp_path: Path) -> None:
        _stored(tmp_path).embedder(Embedder())(["old 1", "old 2", "kept"])
        conn = sqlite3.connect(tmp_path / "name-embeddings.sqlite")
        conn.execute("UPDATE name_vec SET used = 0")
        conn.commit()
        conn.close()
        later = _stored(tmp_path, max_entries=2).embedder(Embedder())
        later(["kept"])
        later(["new 1", "new 2"])
        # Over the bound only by rows this run used, so those all stay.
        assert _rows(tmp_path) == 3
        again = Embedder()
        _stored(tmp_path).embedder(again)(["kept", "new 1", "new 2"])
        assert not again.seen


class TestIdentity:
    def test_names_the_model_its_length_and_the_chromadb_version(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("importlib.metadata.version", lambda _name: "9.9")
        monkeypatch.setattr(search, "_EF", Embedder())
        monkeypatch.setattr(search, "_EF_LOADED", True)
        _stored(tmp_path, embedder_id=None).embedder(search.embed_texts)(["a"])
        assert _query(tmp_path, "SELECT DISTINCT embedder FROM name_vec") == [
            ("chromadb-default:9.9:all-MiniLM-L6-v2:384",)
        ]

    def test_rows_of_another_length_are_embedded_again(self, tmp_path: Path) -> None:
        _stored(tmp_path).embedder(Embedder())(["a", "b"])

        def shorter(texts: list[str]) -> list[list[float]]:
            return [_vector(t)[:8] for t in texts]

        got = _stored(tmp_path).embedder(shorter)(["new", "a", "b"])
        assert _lists(got) == shorter(["new", "a", "b"])
        assert _query(tmp_path, "SELECT DISTINCT dim FROM name_vec") == [(8,)]

    def test_the_cosine_refuses_vectors_of_different_lengths(self) -> None:
        with pytest.raises(ValueError, match="different lengths"):
            _cosine([1.0, 0.0], [1.0])

    def test_a_ragged_embedder_is_no_match(self) -> None:
        pages = [SubjectPage(name="Alpha", uid="a")]
        result = resolve_same_subject("Delta", pages, embedder=lambda _texts: [[1.0, 0.0], [1.0]])
        assert result == NoMatch()


class TestFailures:
    @pytest.mark.parametrize(
        "error", [PermissionError("read only"), local.LocalRefusal("in a store")]
    )
    def test_an_error_that_is_not_sqlites_does_not_fail_the_check(self, error: Exception) -> None:
        def refuse() -> Any:
            raise error

        cache = NameVectorCache(connect=refuse, embedder_id="stub-1")
        assert _lists(cache.embedder(Embedder())(["a"])) == [_vector("a")]

    def test_a_file_that_stays_damaged_does_not_fail_the_check(self, tmp_path: Path) -> None:
        path = tmp_path / "name-embeddings.sqlite"
        path.write_bytes(b"not a database" * 100)
        cache = NameVectorCache(
            connect=partial(local.sqlite, KIND, cache_dir=tmp_path),
            set_aside=lambda: None,
            embedder_id="stub-1",
        )
        assert _lists(cache.embedder(Embedder())(["a"])) == [_vector("a")]

    def test_a_table_of_another_shape_is_set_aside(self, tmp_path: Path) -> None:
        _query(tmp_path, "CREATE TABLE name_vec (key TEXT PRIMARY KEY, vec BLOB)")
        _stored(tmp_path).embedder(Embedder())(["a"])
        assert _rows(tmp_path) == 1
        assert (tmp_path / "name-embeddings.sqlite.corrupt").exists()

    def test_a_short_answer_is_refused(self) -> None:
        cache = NameVectorCache()
        assert cache.embedder(lambda _texts: [[1.0]])(["a", "b"]) is None

    def test_an_interrupted_fill_keeps_its_committed_batches(self, tmp_path: Path) -> None:
        texts = [f"name {i}" for i in range(150)]
        calls: list[int] = []

        def stops(batch: list[str]) -> list[list[float]]:
            calls.append(len(batch))
            if len(calls) == 3:
                raise KeyboardInterrupt
            return [_vector(t) for t in batch]

        with pytest.raises(KeyboardInterrupt):
            _stored(tmp_path).embedder(stops)(texts)
        assert calls == [64, 64, 22]
        assert _rows(tmp_path) == 128


class Clock:
    """A monotonic clock that only the embedder moves."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class SlowEmbedder(Embedder):
    def __init__(self, clock: Clock, seconds: float, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.clock = clock
        self.seconds = seconds
        self.batches = 0

    def __call__(self, texts: list[str]) -> list[list[float]]:
        self.batches += 1
        self.clock.now += self.seconds
        return super().__call__(texts)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr("time.monotonic", fake)
    return fake


class TestDeadlines:
    TEXTS = [f"name {i}" for i in range(300)]

    @pytest.mark.parametrize("bound", ["run", "file"])
    def test_a_fill_stops_within_one_batch_and_resumes(
        self, tmp_path: Path, clock: Clock, bound: str
    ) -> None:
        slow = SlowEmbedder(clock, 40)
        cache = _stored(tmp_path)
        cache.stop_at(**{bound: clock.now + 50})
        with pytest.raises(NameCheckStopped) as stopped:
            cache.embedder(slow)(self.TEXTS)
        assert stopped.value.bound == bound
        assert slow.batches == 2
        assert _rows(tmp_path) == 128

        rest = Embedder()
        assert len(_stored(tmp_path).embedder(rest)(self.TEXTS)) == 300
        assert sum(rest.seen.values()) == 300 - 128

    def test_the_file_limit_leaves_a_warm_check_alone(self, clock: Clock) -> None:
        cache = NameVectorCache()
        embed = cache.embedder(Embedder())
        embed(["a", "b"])
        cache.stop_at(file=clock.now - 1)
        assert embed(["new", "a", "b"]) is not None
        cache.stop_at(run=clock.now - 1)
        with pytest.raises(NameCheckStopped):
            embed(["newer", "a", "b"])

    def test_a_long_fill_says_how_far_it_is(
        self, clock: Clock, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="athenaeum")
        NameVectorCache().embedder(SlowEmbedder(clock, 40))(self.TEXTS)
        lines = [r.getMessage() for r in caplog.records if "name-embeddings" in r.getMessage()]
        assert [line.split("status=tick ")[1] for line in lines] == [
            f"done={n} total=300" for n in (64, 128, 192, 256)
        ]


class TestEviction:
    def _aged(self, cache_dir: Path, ages: dict[str, int]) -> None:
        """Store each name as last used *ages* seconds ago."""
        for name, age in ages.items():
            _stored(cache_dir).embedder(Embedder())([name])
            _query(
                cache_dir,
                f"UPDATE name_vec SET used = {int(time.time()) - age} "
                f"WHERE rowid = (SELECT MAX(rowid) FROM name_vec)",
            )

    def _kept(self, cache_dir: Path, names: list[str]) -> list[str]:
        missing = Embedder()
        _stored(cache_dir).embedder(missing)(names)
        return [n for n in names if n not in missing.seen]

    def test_rows_of_the_last_two_days_stay(self, tmp_path: Path) -> None:
        self._aged(tmp_path, {"last night": 30 * 3600, "last week": 7 * 86400})
        _stored(tmp_path, max_entries=1).embedder(Embedder())(["new"])
        assert self._kept(tmp_path, ["last night", "last week"]) == ["last night"]

    def test_the_oldest_row_goes_first(self, tmp_path: Path) -> None:
        self._aged(tmp_path, {"newer": 5 * 86400, "oldest": 9 * 86400})
        _stored(tmp_path, max_entries=2).embedder(Embedder())(["new"])
        assert self._kept(tmp_path, ["newer", "oldest"]) == ["newer"]


class TestVectorisedComparison:
    """numpy only narrows what Python scores; the results are Python's own."""

    PAGES = [SubjectPage(name=n, uid=n) for n in [*EXISTING, "Beta Person"]]
    CASES = [
        {"delta": "beta person"},  # match, with two equal scores to keep in order
        {"delta": "alpha person"},  # one
        {},  # no match
    ]

    def _resolve(self, same: dict[str, str], reply: str) -> tuple[Any, list[Any]]:
        seen: list[Any] = []

        def confirm(_cand: SubjectPage, top: Any) -> Any:
            seen.append([(page.uid, score) for page, score in top])
            return Ambiguous(("a", "b")) if reply == "ambiguous" else Match(top[0][0].uid)

        embed = NameVectorCache().embedder(Embedder(same=same))
        return resolve_same_subject("Delta", self.PAGES, embedder=embed, confirm=confirm), seen

    @pytest.mark.parametrize("reply", ["match", "ambiguous"])
    @pytest.mark.parametrize("same", CASES)
    def test_agrees_with_pure_python(
        self, monkeypatch: pytest.MonkeyPatch, same: dict[str, str], reply: str
    ) -> None:
        pytest.importorskip("numpy")
        vectorised = self._resolve(same, reply)
        monkeypatch.setitem(sys.modules, "numpy", None)  # the import now fails
        assert self._resolve(same, reply) == vectorised
        assert bool(vectorised[1]) == bool(same)

    def test_only_vectors_near_the_threshold_are_scored(self) -> None:
        pytest.importorskip("numpy")
        vecs = [[1.0, 0.0], [0.0, 1.0], [0.0, 0.0], [0.8, 0.6]]
        assert _near_threshold([1.0, 0.0], vecs, 0.8) == [0, 3]
        assert list(_near_threshold([1.0, 0.0], [[1.0], [1.0, 0.0]], 0.8)) == [0, 1]


class TestSameResults:
    """Cached and uncached runs decide alike and send the model the same request."""

    CASES = [
        ("MATCH: uid00000", "match uid00000"),
        ("AMBIGUOUS: uid00000, uid00001", "ambiguous ['uid00000', 'uid00001']"),
        ("NO_MATCH", "no_match"),
    ]

    @pytest.mark.parametrize(("reply", "expected"), CASES)
    def test_decision_scores_and_requests(
        self,
        tmp_path: Path,
        content_reader,
        monkeypatch: pytest.MonkeyPatch,
        reply: str,
        expected: str,
    ) -> None:
        near = Embedder(same={"delta person": "alpha person"})
        monkeypatch.setattr("athenaeum.entity_resolution.embed_texts", near)
        wiki = _wiki(tmp_path)
        cache_dir = tmp_path / "cache"
        _stored(cache_dir).embedder(near)([n.casefold() for n in EXISTING])

        def observe(cache: Any) -> tuple[str, list[Any]]:
            index = wiki_index(wiki, reader=content_reader)
            index.name_vectors = cache
            client = _client(reply)
            outcome = _check(index, "Delta Person", client)
            return outcome, client.messages.create.call_args_list

        near.seen.clear()
        cached = observe(_stored(cache_dir))
        # The cached side read the stored vectors and embedded only the new name.
        assert near.seen == Counter(["delta person"])
        fresh = observe(SimpleNamespace(embedder=lambda embed: embed))
        assert near.seen["alpha person"] == 1
        assert cached[0] == fresh[0] == expected
        assert cached[1] == fresh[1]
        assert len(cached[1]) == 1

    def test_resolver_scores_are_equal(self, tmp_path: Path) -> None:
        pages = [SubjectPage(name=n, uid=n) for n in EXISTING]
        stub = Embedder(same={"delta": "beta person"})
        _stored(tmp_path).embedder(stub)([n.casefold() for n in EXISTING])
        seen: list[list[float]] = []

        def confirm(_cand: SubjectPage, top: Any) -> Any:
            seen.append([score for _, score in top])
            return object()

        for embedder in (stub, _stored(tmp_path).embedder(stub)):
            resolve_same_subject("Delta", pages, embedder=embedder, confirm=confirm)
        assert seen[0] == pytest.approx(seen[1], abs=1e-12)
        assert seen[0]


def _knowledge(tmp_path: Path, pages: list[str]) -> Path:
    """A committed knowledge root with those person pages and no raw files yet."""
    root = tmp_path / "knowledge"
    for i, name in enumerate(pages):
        _write_page(root / "wiki", f"uid{i:05d}", name)
    (root / "raw" / "sessions").mkdir(parents=True)
    (root / "raw" / "sessions" / ".gitkeep").write_text("")
    for args in (
        ["init", "-q", "-b", "test-branch"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test Runner"],
        ["add", "-A"],
        ["commit", "-q", "-m", "seed"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True)
    return root


@pytest.mark.parametrize("bound", ["run", "file"])
def test_a_compile_run_cut_in_the_fill_writes_nothing_and_the_next_one_decides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, bound: str
) -> None:
    """athenaeum#4190: a deadline met while embedding defers the file, whole.

    The new name matches an existing page, so a comparison cut short and read as
    "no duplicate" would create a second page for it.
    """
    existing = [f"Existing Person {i}" for i in range(200)]
    slow = SlowEmbedder(clock, 100, same={"delta person": "existing person 199"})
    monkeypatch.setattr(search, "_EF", slow)
    monkeypatch.setattr(search, "_EF_LOADED", True)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(
        "athenaeum.librarian.effective_raw_file_runtime_limit",
        lambda *_a, **_k: 150.0 if bound == "file" else 100_000.0,
    )
    root = _knowledge(tmp_path, existing)
    raw = root / "raw" / "sessions" / "20240410T120000Z-aabbccd0.md"
    raw.write_text("Met Delta Person.\n")
    monkeypatch.setattr(
        "athenaeum.librarian.tier2_classify",
        lambda *_a, **_k: [
            ClassifiedEntity(
                name="Delta Person",
                entity_type="person",
                tags=[],
                access="internal",
                is_new=True,
                existing_uid=None,
                observations="Met.",
            )
        ],
    )
    decided: list[str] = []
    real_resolve = resolve_same_subject

    def resolve(*args: Any, **kwargs: Any) -> Any:
        result = real_resolve(*args, **{**kwargs, "confirm": lambda _c, top: Match(top[0][0].uid)})
        decided.append(type(result).__name__ + " " + getattr(result, "uid", ""))
        raise _Decided

    class _Decided(Exception):
        """Stops the file once the name is decided: the writes are not under test."""

    monkeypatch.setattr("athenaeum.tiers.resolve_same_subject", resolve)

    def compile_once(**kwargs: Any) -> int:
        kstore = storage.open_facade(storage.load_config(root), root)
        with storage.acting_as(RequestContext.system("cli")):
            return run(raw_store=kstore, wiki_store=kstore, store=kstore, **kwargs)

    def pages() -> dict[str, str]:
        return {
            p.name: p.read_text()
            for p in (root / "wiki").glob("*.md")
            if not p.name.startswith("_")
        }

    if bound == "file":
        _no_prefill(monkeypatch)
    before = pages()
    cut = compile_once(max_runtime=150) if bound == "run" else compile_once()
    assert cut == EXIT_GRACEFUL_PARTIAL
    assert decided == []
    # "run": the entity phase's own deadline falls before the run's, inside batch 1.
    batches = 1 if bound == "run" else 2
    assert slow.batches == batches
    assert pages() == before
    assert raw.exists()
    assert _rows(tmp_path / "cache") == 64 * batches

    monkeypatch.setattr(
        "athenaeum.librarian.effective_raw_file_runtime_limit", lambda *_a, **_k: 100_000.0
    )
    slow.seen.clear()
    compile_once()
    assert decided == ["Match uid00199"]
    assert slow.seen["existing person 0"] == 0
    assert slow.seen["existing person 199"] == 1


def _cold_tick_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    *,
    pages: int,
    files: int = 1,
    file_limit: float = 150.0,
    classify_seconds: float = 0.0,
) -> tuple[Path, SlowEmbedder, list[Path]]:
    """A cold cache over *pages* names, 100 s a batch, one new name per raw file."""
    existing = [f"Existing Person {i}" for i in range(pages)]
    slow = SlowEmbedder(clock, 100, same={"delta person": f"existing person {pages - 1}"})
    monkeypatch.setattr(search, "_EF", slow)
    monkeypatch.setattr(search, "_EF_LOADED", True)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(
        "athenaeum.librarian.effective_raw_file_runtime_limit", lambda *_a, **_k: file_limit
    )

    def classify(*_args: Any, **_kwargs: Any) -> list[ClassifiedEntity]:
        clock.now += classify_seconds
        return [
            ClassifiedEntity(
                name="Delta Person",
                entity_type="person",
                tags=[],
                access="internal",
                is_new=True,
                existing_uid=None,
                observations="Met.",
            )
        ]

    monkeypatch.setattr("athenaeum.librarian.tier2_classify", classify)
    root = _knowledge(tmp_path, existing)
    raws = [root / "raw" / "sessions" / f"2024041{n}T120000Z-aabbccd{n}.md" for n in range(files)]
    for raw in raws:
        raw.write_text("Met Delta Person.\n")
    return root, slow, raws


def _decide_only(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stop each file once its name is decided, recording the decision."""
    decided: list[str] = []
    real_resolve = resolve_same_subject

    class Decided(Exception):
        pass

    def resolve(*args: Any, **kwargs: Any) -> Any:
        result = real_resolve(*args, **{**kwargs, "confirm": lambda _c, top: Match(top[0][0].uid)})
        decided.append(type(result).__name__ + " " + getattr(result, "uid", ""))
        raise Decided

    monkeypatch.setattr("athenaeum.tiers.resolve_same_subject", resolve)
    return decided


def _compile(root: Path, **kwargs: Any) -> int:
    kstore = storage.open_facade(storage.load_config(root), root)
    with storage.acting_as(RequestContext.system("cli")):
        return run(raw_store=kstore, wiki_store=kstore, store=kstore, **kwargs)


def _no_prefill(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave every name to the check's own fill, as for names added mid-run."""
    monkeypatch.setattr(NameVectorCache, "prefill", lambda self, embed, texts: None)


def _full_path(monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    """A fake model client, and a fixed confirmation, so the file goes on to write."""
    monkeypatch.setattr("anthropic.Anthropic", lambda *_a, **_k: _client("# Page\n\nBody."))
    real_resolve = resolve_same_subject

    def resolve(*args: Any, **kwargs: Any) -> Any:
        confirm = (
            (lambda _c, top: Match(top[0][0].uid))
            if answer == "match"
            else (lambda _c, _top: NoMatch())
        )
        return real_resolve(*args, **{**kwargs, "confirm": confirm})

    monkeypatch.setattr("athenaeum.tiers.resolve_same_subject", resolve)


def _counted_classify(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    from athenaeum import librarian

    real = librarian.tier2_classify
    calls = [0]

    def classify(*args: Any, **kwargs: Any) -> Any:
        calls[0] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(librarian, "tier2_classify", classify)
    return calls


@pytest.mark.parametrize("answer", ["match", "nomatch"])
@pytest.mark.parametrize("mode", ["writable", "read-only"])
def test_filling_names_is_not_charged_to_the_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
    mode: str,
    answer: str,
) -> None:
    """athenaeum#4190: a fill longer than the file's limit is not an overrun."""
    root, _slow, raws = _cold_tick_setup(tmp_path, monkeypatch, clock, pages=600)
    _break_cache(monkeypatch, mode)
    _full_path(monkeypatch, answer)
    caplog.set_level(logging.WARNING, logger="athenaeum")

    _compile(root, max_runtime=100_000)

    assert "over-bound" not in caplog.text
    assert not (root / "wiki" / "_quarantine_candidates.json").exists()
    if answer == "nomatch":
        assert not raws[0].exists()


def test_a_cut_fill_does_not_pay_for_classifying_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, _slow, _raws = _cold_tick_setup(
        tmp_path, monkeypatch, clock, pages=600, file_limit=100_000.0
    )
    calls = _counted_classify(monkeypatch)
    decided = _decide_only(monkeypatch)
    ticks = 0
    while not decided and ticks < 8:
        _compile(root, max_runtime=400)
        ticks += 1
    assert decided == ["Match uid00599"]
    assert ticks > 1
    assert calls[0] == 1


def test_a_file_that_never_classifies_waits_for_no_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """A structured page is written without a classify call, on a cold cache."""
    root, slow, raws = _cold_tick_setup(tmp_path, monkeypatch, clock, pages=600)
    raws[0].write_text("---\nuid: cafe0001\ntype: person\nname: Casey Example\n---\n\nA note.\n")
    calls = _counted_classify(monkeypatch)

    _compile(root, max_runtime=90)

    assert not raws[0].exists()
    assert calls[0] == 0
    assert slow.batches == 0


def test_a_file_held_for_an_unusable_cache_is_tried_again_once_it_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, _slow, _raws = _cold_tick_setup(
        tmp_path, monkeypatch, clock, pages=200, file_limit=100_000.0
    )
    decided = _decide_only(monkeypatch)
    ledger = root / "wiki" / "_stuck_files.json"
    with monkeypatch.context() as broken:
        _break_cache(broken, "read-only")
        _compile(root, max_runtime=90)
        assert "NameCheckStopped" in ledger.read_text()
        # Still unusable: the file stays held, in its backoff window.
        _compile(root, max_runtime=100_000)
        assert decided == []

    _compile(root, max_runtime=100_000)

    assert decided == ["Match uid00199"]


@pytest.mark.parametrize(("bound", "files", "deferred"), [("file", 1, 1), ("run", 3, 3)])
def test_a_cut_check_defers_its_file_and_a_run_cut_stops_the_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    bound: str,
    files: int,
    deferred: int,
) -> None:
    root, _slow, _raws = _cold_tick_setup(
        tmp_path,
        monkeypatch,
        clock,
        pages=600,
        files=files,
        file_limit=150.0 if bound == "file" else 100_000.0,
    )
    _no_prefill(monkeypatch)
    calls = _counted_classify(monkeypatch)
    _decide_only(monkeypatch)
    stats: dict[str, Any] = {}

    _compile(root, out_run_stats=stats, **({} if bound == "file" else {"max_runtime": 90}))

    assert len(stats["deferred_refs"]) == deferred
    assert calls[0] == 1


@pytest.mark.parametrize(("progress", "tripped"), [((64, 600), False), (None, True)])
def test_stored_names_are_progress_to_the_zero_yield_alarm(
    progress: tuple[int, int] | None, tripped: bool
) -> None:
    ctx = SimpleNamespace(
        usage=SimpleNamespace(api_calls=1, attempted_calls=1),
        files_processed_count=0,
        in_flight_refs=[],
        deferred_refs=["a"],
        name_fill_progress=progress,
    )
    assert _zero_yield_tripped(ctx, []) is tripped


@pytest.mark.parametrize(
    ("error", "tries"),
    [(sqlite3.OperationalError("database is locked"), 2), (PermissionError(13, "no"), 1)],
)
def test_only_a_lock_is_retried_and_only_once(clock: Clock, error: Exception, tries: int) -> None:
    opens: list[int] = []

    def refuse() -> Any:
        opens.append(1)
        raise error

    cache = NameVectorCache(connect=refuse, embedder_id="stub-1")
    embed = cache.embedder(Embedder())
    for text in ("a", "b", "c"):
        embed([text])
        clock.now += 61
    assert len(opens) == tries
    assert not cache._purged


def _break_cache(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    real_sqlite = local.sqlite

    def opened(name: str, **kwargs: Any) -> Any:
        if name != KIND:
            return real_sqlite(name, **kwargs)
        if mode == "locked":
            raise sqlite3.OperationalError("database is locked")
        if mode == "read-only":
            raise PermissionError(13, "Permission denied")
        conn = real_sqlite(name, **kwargs)
        if mode == "full":
            conn.execute("PRAGMA max_page_count=3")
        return conn

    monkeypatch.setattr(local, "sqlite", opened)


@pytest.mark.parametrize("files", [1, 3])
@pytest.mark.parametrize("mode", ["writable", "locked", "read-only", "full"])
def test_a_cold_cache_is_decided_within_a_few_ticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, mode: str, files: int
) -> None:
    """athenaeum#4190: whatever the cache can keep, the same file is not deferred for ever.

    The file limit fits two batches of 600 names. A store keeps them for the next
    tick; without one the limit does not cut the fill.
    """
    root, slow, _raws = _cold_tick_setup(tmp_path, monkeypatch, clock, pages=600, files=files)
    decided = _decide_only(monkeypatch)
    _break_cache(monkeypatch, mode)
    ticks = 0
    while not decided and ticks < 6:
        _compile(root)
        ticks += 1
    assert decided and decided[0] == "Match uid00599"
    assert ticks == 1 if mode != "writable" else ticks <= 5


@pytest.mark.parametrize(
    ("max_runtime", "exit_code"),
    [(90, EXIT_GRACEFUL_PARTIAL), (150, EXIT_LIBRARIAN_REFUSAL)],
    ids=["run-deadline", "entity-deadline"],
)
def test_a_run_cut_with_an_unwritable_cache_is_counted_and_said(
    max_runtime: int,
    exit_code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root, _slow, raws = _cold_tick_setup(
        tmp_path, monkeypatch, clock, pages=600, file_limit=100_000.0
    )
    decided = _decide_only(monkeypatch)
    _break_cache(monkeypatch, "read-only")
    caplog.set_level(logging.INFO, logger="athenaeum")
    stats: dict[str, Any] = {}

    assert _compile(root, max_runtime=max_runtime, out_run_stats=stats) == exit_code
    assert decided == []
    assert raws[0].exists()
    assert len(stats["deferred_refs"]) == 1
    assert "name_cache=unavailable:PermissionError" in caplog.text
    assert "files=0" in caplog.text
    (ledger,) = (root / "wiki").glob("_*stuck*")
    assert "name-check" in ledger.read_text()
    assert "cache unavailable" in ledger.read_text()


def test_a_cut_after_names_were_stored_is_not_counted_as_stuck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """The store takes one batch and then fails: that run still made progress."""
    root, _slow, _raws = _cold_tick_setup(
        tmp_path, monkeypatch, clock, pages=600, file_limit=100_000.0
    )
    decided = _decide_only(monkeypatch)
    real_sqlite = local.sqlite
    opens: list[str] = []

    def opened(name: str, **kwargs: Any) -> Any:
        if name == KIND:
            opens.append(name)
            # The lookup and the first batch's save work; the disk then fails.
            if len(opens) > 2:
                raise PermissionError(13, "Permission denied")
        return real_sqlite(name, **kwargs)

    monkeypatch.setattr(local, "sqlite", opened)

    assert _compile(root, max_runtime=400) == EXIT_GRACEFUL_PARTIAL
    assert decided == []
    assert _slow.batches > 1
    assert _rows(tmp_path / "cache") == 64
    assert not list((root / "wiki").glob("_*stuck*"))


@pytest.mark.parametrize("pages", [40, 200])
def test_a_file_over_its_limit_before_the_check_takes_the_over_budget_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
    pages: int,
) -> None:
    root, slow, raws = _cold_tick_setup(
        tmp_path, monkeypatch, clock, pages=pages, classify_seconds=1_000
    )
    monkeypatch.setattr("anthropic.Anthropic", lambda *_a, **_k: _client("# Page\n\nBody."))
    real_resolve = resolve_same_subject
    monkeypatch.setattr(
        "athenaeum.tiers.resolve_same_subject",
        lambda *a, **k: real_resolve(*a, **{**k, "confirm": lambda _c, _top: NoMatch()}),
    )
    caplog.set_level(logging.WARNING, logger="athenaeum")

    _compile(root, max_runtime=100_000)

    assert sum(slow.seen.values()) == pages + 1
    assert "over-bound" in caplog.text
    ledger = root / "wiki" / "_quarantine_candidates.json"
    assert raws[0].name in ledger.read_text()


def test_a_locked_cache_is_tried_once_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    real_sqlite = local.sqlite
    opens: list[bool] = []
    held = [True]

    def opened() -> Any:
        opens.append(held[0])
        if held[0]:
            raise sqlite3.OperationalError("database is locked")
        return real_sqlite(KIND, cache_dir=tmp_path, busy_timeout_ms=200)

    cache = NameVectorCache(connect=opened, embedder_id="stub-1")
    embed = cache.embedder(Embedder())
    embed(["a"])
    held[0] = False
    embed(["b"])
    assert len(opens) == 1
    clock.now += 61
    embed(["c"])
    assert cache.unavailable is None
    assert _rows(tmp_path) == 1


def test_a_compile_run_keeps_name_vectors_for_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The run stores the default embedder's vectors in the cache dir it was given,
    replaces a damaged file there, and waits once for a file another process holds."""
    stub = Embedder()
    monkeypatch.setattr(search, "_EF", stub)
    monkeypatch.setattr(search, "_EF_LOADED", True)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    cache_dir = tmp_path / "run-cache"
    cache_dir.mkdir()
    (cache_dir / "name-embeddings.sqlite").write_bytes(b"not a database" * 100)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "env-cache"))
    caches: list[NameVectorCache] = []

    root = tmp_path / "knowledge"
    _write_page(root / "wiki", "uid00000", "Alpha Person")
    sessions = root / "raw" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / ".gitkeep").write_text("")
    for args in (
        ["init", "-q", "-b", "test-branch"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test Runner"],
        ["add", "-A"],
        ["commit", "-q", "-m", "seed"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True)

    def fake_process_one(raw, index, *args: Any, **kwargs: Any) -> Any:
        _check(index, "Delta Person", _client())
        caches.append(index.name_vectors)
        return SimpleNamespace(created=[], updated=[], escalated=[], skipped=[raw.ref])

    monkeypatch.setattr("athenaeum.librarian.process_one", fake_process_one)

    def compile_once(n: int) -> None:
        (sessions / f"2024041{n}T120000Z-aabbccd{n}.md").write_text("A note.\n")
        kstore = storage.open_facade(storage.load_config(root), root)
        with storage.acting_as(RequestContext.system("cli")):
            assert run(raw_store=kstore, wiki_store=kstore, store=kstore, cache_dir=cache_dir) == 0

    compile_once(0)
    assert stub.seen["alpha person"] == 1
    compile_once(1)
    assert stub.seen["alpha person"] == 1
    assert _rows(cache_dir) == 2
    assert (cache_dir / "name-embeddings.sqlite.corrupt").exists()

    # The run's own wiring, with its own busy timeout, against a held file.
    # Stated, rather than resting on sqlite3's default of the same length.
    assert caches[-1]._connect.keywords["busy_timeout_ms"] == 5_000  # type: ignore[union-attr]
    holder = sqlite3.connect(cache_dir / "name-embeddings.sqlite")
    holder.execute("BEGIN EXCLUSIVE")
    caplog.clear()
    try:
        cached = caches[-1].embedder(search.embed_texts)
        started = time.monotonic()
        assert cached(["held one"]) is not None
        first = time.monotonic() - started
        for name in ("held two", "held three"):
            assert cached([name]) is not None
        rest = time.monotonic() - started - first
    finally:
        holder.close()
    assert 4 < first < 9
    assert rest < 1
    assert caplog.text.count("name embedding cache unavailable") == 1


# --- Release bounds and a model that is down (athenaeum#4190) -------------------


def _stuck_entries(root: Path) -> list[dict[str, Any]]:
    ledger = root / "wiki" / "_stuck_files.json"
    return list(json.loads(ledger.read_text())["files"].values()) if ledger.exists() else []


@pytest.mark.parametrize(("backoff", "paid"), [(None, 3), ("0", 5)], ids=["backoff", "none"])
def test_a_cache_that_passes_the_test_write_and_then_fails_stops_being_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, backoff: str | None, paid: int
) -> None:
    root, _slow, _raws = _cold_tick_setup(
        tmp_path, monkeypatch, clock, pages=600, file_limit=100_000.0
    )
    if backoff is not None:
        monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", backoff)
    calls = _counted_classify(monkeypatch)
    _decide_only(monkeypatch)
    _break_cache(monkeypatch, "read-only")
    monkeypatch.setattr(NameVectorCache, "usable", lambda self: True)

    for _tick in range(8):
        _compile(root, max_runtime=400)

    assert calls[0] == paid
    (entry,) = _stuck_entries(root)
    assert entry["releases"] == 2
    assert entry["escalated"] is (backoff == "0")


def test_a_release_takes_back_only_what_the_cache_caused(tmp_path: Path) -> None:
    ctx = SimpleNamespace(cache_dir=tmp_path / "cache", config=None)
    kept = {"hash": "h", "failures": 2, "escalated": False, "last_error": "TransientAPIError"}
    spent = {
        "hash": "h",
        "failures": 1,
        "cache_failures": 1,
        "releases": 2,
        "escalated": False,
        "last_error": "NameCheckStopped",
    }
    ledger: dict[str, dict[str, Any]] = {
        "other.md": dict(kept),
        "spent.md": dict(spent),
        "old.md": {"hash": "h", "failures": 7, "escalated": True, "last_error": "NameCheckStopped"},
        "only.md": {
            "hash": "h",
            "failures": 3,
            "cache_failures": 3,
            "escalated": True,
            "last_error": "NameCheckStopped",
            "last_failed": "2024-04-10T00:00:00Z",
        },
    }

    assert _release_name_check_holds(ctx, ledger) == 2

    assert ledger["other.md"] == kept
    assert ledger["spent.md"] == spent
    assert ledger["old.md"]["failures"] == 6
    assert ledger["old.md"]["escalated"] is True
    assert ledger["only.md"] == {
        "hash": "h",
        "failures": 0,
        "cache_failures": 0,
        "releases": 1,
        "escalated": False,
    }


def test_a_release_restores_the_failure_the_cache_one_covered(tmp_path: Path) -> None:
    ledger: dict[str, dict[str, Any]] = {}
    raw = SimpleNamespace(ref="a.md", path=tmp_path / "a.md", content="x")
    (tmp_path / "a.md").write_text("x")
    for error in ("ValueError", "ValueError", "NameCheckStopped"):
        _record_stuck_failure(ledger, raw, error=error, action=None, threshold=3)
    assert ledger["a.md"]["escalated"] is True

    _release_name_check_holds(SimpleNamespace(cache_dir=tmp_path / "cache", config=None), ledger)

    entry = ledger["a.md"]
    assert (entry["failures"], entry["last_error"]) == (2, "ValueError")
    assert entry["escalated"] is False


class DownEmbedder(SlowEmbedder):
    down = True

    def __call__(self, texts: list[str]) -> list[list[float]]:
        if self.down:
            raise RuntimeError("model fell over")
        return super().__call__(texts)


def _model_down(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    *,
    warm: bool,
    files: int = 1,
    pages: int = 100,
) -> tuple[Path, DownEmbedder, list[Path]]:
    """A model client and a match confirmation over an embedder that raises."""
    root, slow, raws = _cold_tick_setup(
        tmp_path, monkeypatch, clock, pages=pages, files=files, file_limit=100_000.0
    )
    slow.__class__ = DownEmbedder
    assert isinstance(slow, DownEmbedder)
    if warm:
        slow.down = False
        monkeypatch.setattr(slow, "seconds", 0)
        names = [f"existing person {i}" for i in range(100)]
        _stored(tmp_path / "cache", embedder_id=None).prefill(search.embed_texts, names)
        slow.down = True
    _full_path(monkeypatch, "match")
    return root, slow, raws


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_a_model_that_is_down_defers_before_any_model_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
    warm: bool,
) -> None:
    root, _slow, raws = _model_down(tmp_path, monkeypatch, clock, warm=warm, files=2)
    calls = _counted_classify(monkeypatch)
    caplog.set_level(logging.INFO, logger="athenaeum")
    stats: dict[str, Any] = {}

    for _tick in range(3):
        _compile(root, out_run_stats=stats)

    assert calls[0] == 0
    assert [r.exists() for r in raws] == [True, True]
    assert len(stats["deferred_refs"]) == 2
    assert "name_model_down=2" in caplog.text
    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert sum("deferred 2 file(s) before any model call" in m for m in warned) == 3
    assert not any("; deferring " in m for m in warned)
    assert [(e["failures"], e["model_waits"]) for e in _stuck_entries(root)] == [(0, 3), (0, 3)]


def test_a_file_does_not_wait_for_the_model_for_ever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, _slow, raws = _model_down(tmp_path, monkeypatch, clock, warm=False)
    calls = _counted_classify(monkeypatch)

    for _tick in range(4):
        _compile(root)

    assert calls[0] == 1
    assert not raws[0].exists()
    assert _stuck_entries(root) == []


def test_a_recovered_model_compares_the_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, slow, raws = _model_down(tmp_path, monkeypatch, clock, warm=False)
    _compile(root)
    slow.down = False
    decided = _decide_only(monkeypatch)

    _compile(root)

    assert decided == ["Match uid00099"]


def test_an_install_without_an_embedder_compiles_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, _slow, raws = _model_down(tmp_path, monkeypatch, clock, warm=False)
    monkeypatch.setattr("athenaeum.librarian.embedder_installed", lambda: False)
    calls = _counted_classify(monkeypatch)
    stats: dict[str, Any] = {}

    _compile(root, out_run_stats=stats)

    assert calls[0] == 1
    assert not raws[0].exists()
    assert stats.get("deferred_refs", []) == []


@pytest.mark.parametrize("found", [True, False])
def test_embedder_installed_asks_for_the_package(
    monkeypatch: pytest.MonkeyPatch, found: bool
) -> None:
    monkeypatch.setattr("importlib.util.find_spec", lambda _name: object() if found else None)
    assert embedder_installed() is found


def test_the_names_are_looked_ahead_once_per_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, _slow, _raws = _cold_tick_setup(
        tmp_path, monkeypatch, clock, pages=100, files=3, file_limit=100_000.0
    )
    _full_path(monkeypatch, "match")
    calls = _counted_classify(monkeypatch)
    looked: list[int] = []
    real = NameVectorCache.prefill

    def prefill(self: NameVectorCache, embed: Any, texts: list[str]) -> bool:
        looked.append(len(texts))
        return real(self, embed, texts)

    monkeypatch.setattr(NameVectorCache, "prefill", prefill)

    _compile(root, max_runtime=100_000)

    assert calls[0] == 3
    assert len(looked) == 1


def test_waiting_and_uncompared_names_are_reported_and_cleared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, slow, raws = _model_down(tmp_path, monkeypatch, clock, warm=False)
    store = storage.open_facade(storage.load_config(root), root)
    with storage.acting_as(RequestContext.system("cli")):
        _compile(root)
        first = check_name_comparison(store)
        for _tick in range(3):
            _compile(root)
        second = check_name_comparison(store)
        listed = list(stuck_ledger.load_uncompared_names(store).values())

    assert (first.status, second.status) == ("warn", "warn")
    assert "1 file(s) waiting" in first.detail
    assert "0 file(s) waiting" in second.detail and "1 page(s) created" in second.detail
    assert [entry["name"] for entry in listed] == ["Delta Person"]


def test_the_counter_clears_when_the_model_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, slow, raws = _model_down(tmp_path, monkeypatch, clock, warm=False)
    _compile(root)
    assert [e["model_waits"] for e in _stuck_entries(root)] == [1]
    ledger: dict[str, dict[str, Any]] = {
        "waited.md": {"hash": "h", "failures": 0, "escalated": False, "model_waits": 2},
        "failed.md": {"hash": "h", "failures": 1, "escalated": False, "model_waits": 2},
    }
    _clear_model_waits(ledger)
    assert ledger == {"failed.md": {"hash": "h", "failures": 1, "escalated": False}}
    slow.down = False
    _compile(root)
    assert _stuck_entries(root) == []


def test_an_uncompared_page_is_queued_beside_its_near_name_once(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path, ["Delta Person", "Alpha Person"])
    _write_page(wiki, "new00001", "Delta P. Person")
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
    embedder = Embedder(same={"delta p. person": "delta person"})
    down = [True]

    def embed(texts: list[str]) -> list[list[float]] | None:
        return None if down[0] else embedder(texts)

    with storage.acting_as(RequestContext.system("cli")):
        stuck_ledger.write_uncompared_names(store, {"new00001": {"name": "x"}})
        assert queue_uncompared_names(store, embedder=embed)["waiting"] == 1
        assert not (wiki / "_pending_merges.md").exists()
        down[0] = False
        counts = queue_uncompared_names(store, embedder=embed)
        assert queue_uncompared_names(store, embedder=embed) == {}

    assert counts == {"compared": 1, "queued": 1, "waiting": 0}
    (pending,) = parse_pending_merges(wiki / "_pending_merges.md")
    assert sorted(Path(s).name for s in pending.sources) == ["new00001.md", "uid00000.md"]
    assert not pending.resolved


def test_a_file_waiting_for_the_model_does_not_use_up_a_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, _slow, _raws = _model_down(tmp_path, monkeypatch, clock, warm=False, files=0)
    for source in ("aaa", "bbb", "ccc", "sessions"):
        (root / "raw" / source).mkdir(exist_ok=True)
        for n in range(2):
            raw = root / "raw" / source / f"2024041{n}T120000Z-aabbccd{n}.md"
            raw.write_text("Met Delta Person.\n")
    calls = _counted_classify(monkeypatch)
    writes: list[int] = []
    real_write = librarian._write_stuck_ledger

    def write(*args: Any, **kwargs: Any) -> None:
        writes.append(1)
        real_write(*args, **kwargs)

    monkeypatch.setattr(librarian, "_write_stuck_ledger", write)
    stats: dict[str, Any] = {}

    _compile(root, max_files=1, out_run_stats=stats)

    assert len(stats["deferred_refs"]) == 8
    assert sorted(e["model_waits"] for e in _stuck_entries(root)) == [1] * 8
    assert len(writes) == 1
    assert calls[0] == 0

    for _tick in range(3):
        _compile(root, max_files=1)

    assert calls[0] == 1
    assert len(list((root / "raw").glob("*/*.md"))) == 7


def test_a_real_run_compares_what_was_left_and_drops_the_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, slow, _raws = _model_down(tmp_path, monkeypatch, clock, warm=False, files=1)
    for _tick in range(4):
        _compile(root)
    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(storage.load_config(root), root)
        assert len(stuck_ledger.load_uncompared_names(store)) == 1
    later = [root / "raw" / "sessions" / f"2024042{n}T120000Z-aabbccd{n}.md" for n in (1, 2)]
    for raw in later:
        raw.write_text("Met Delta Person.\n")
    _compile(root, max_files=1)
    assert [e["model_waits"] for e in _stuck_entries(root)] == [1, 1]
    slow.down = False

    # One place: the other file is not reached, so only the answer clears its count.
    _compile(root, max_files=1)

    assert not any(e.get("model_waits") for e in _stuck_entries(root))
    with storage.acting_as(RequestContext.system("cli")):
        assert stuck_ledger.load_uncompared_names(store) == {}
    pending = parse_pending_merges(root / "wiki" / "_pending_merges.md")
    assert len(pending) == 1


def test_a_skipped_write_keeps_the_page_to_compare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wiki(tmp_path, ["Alpha Person"])
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
    monkeypatch.setattr(librarian, "_wiki_res", lambda _ctx: SimpleNamespace(
        store=store, location=None
    ))
    ctx: Any = SimpleNamespace(uncompared_unsaved={"new00001": {"name": "x"}})
    real_load = stuck_ledger.load_uncompared_names

    def load(*args: Any) -> dict[str, dict[str, Any]]:
        found = real_load(*args)
        (tmp_path / "wiki" / "_uncompared_names.json").write_text('{"files": {}}')
        return found

    with storage.acting_as(RequestContext.system("cli")):
        monkeypatch.setattr(stuck_ledger, "load_uncompared_names", load)
        librarian._save_uncompared(ctx)
        assert list(ctx.uncompared_unsaved) == ["new00001"]
        monkeypatch.setattr(stuck_ledger, "load_uncompared_names", real_load)
        librarian._save_uncompared(ctx)
        assert ctx.uncompared_unsaved == {}
        assert list(real_load(store)) == ["new00001"]


@pytest.mark.parametrize("value", ["2", None, [1]])
def test_a_wait_count_that_is_no_number_counts_as_none(tmp_path: Path, value: Any) -> None:
    path = tmp_path / "a.md"
    path.write_text("first")
    raw = SimpleNamespace(ref="a.md", path=path, content="first")
    ledger: dict[str, dict[str, Any]] = {"a.md": {"model_waits": value}}

    assert _model_waits(ledger, raw) == 0
    _record_model_wait(ledger, raw)
    assert _model_waits(ledger, raw) == 1


def test_doctor_does_not_pass_a_name_check_it_could_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = _wiki(tmp_path, ["Alpha Person"])
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)

    def refused(*_args: Any, **_kwargs: Any) -> None:
        raise storage.AccessDenied("read", "wiki", "not-permitted")

    with storage.acting_as(RequestContext.system("cli")):
        for name in ("_uncompared_names.json", "_stuck_files.json"):
            (wiki / name).write_text("{not json")
            damaged = check_name_comparison(store)
            assert (damaged.status, name in damaged.detail) == ("warn", True)
            for wrong in ("[]", '{"files": []}', '{"files": {"a.md": 2}}'):
                (wiki / name).write_text(wrong)
                assert check_name_comparison(store).status == "warn", wrong
            (wiki / name).unlink()
            (wiki / name).mkdir()
            assert check_name_comparison(store).status == "warn"
            (wiki / name).rmdir()
        monkeypatch.setattr("athenaeum.storage.wiki_dir.DirView._access", refused)
        with pytest.raises(storage.AccessDenied):
            check_name_comparison(store)


def test_uncompared_pages_of_a_surface_are_queued_there(tmp_path: Path) -> None:
    (tmp_path / "athenaeum.yaml").write_text(
        "storage:\n  history: none\n  adapters:\n"
        "    shared: {backing_store: markdown, surface_root: shared}\n"
    )
    shared = tmp_path / "shared"
    _write_page(shared, "uid00000", "Delta Person")
    _write_page(shared, "new00001", "Delta P. Person")
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
    embedder = Embedder(same={"delta p. person": "delta person"})

    with storage.acting_as(RequestContext.system("cli")):
        stuck_ledger.write_uncompared_names(store, {"new00001": {"name": "x"}}, "shared")
        counts = queue_uncompared_names(store, embedder=embedder, location="shared")

    assert counts == {"compared": 1, "queued": 1, "waiting": 0}
    assert len(parse_pending_merges(shared / "_pending_merges.md")) == 1
    assert not (tmp_path / "wiki" / "_pending_merges.md").exists()


def test_a_file_edited_between_runs_keeps_its_count_of_waits(tmp_path: Path) -> None:
    path = tmp_path / "a.md"
    path.write_text("first")
    raw = SimpleNamespace(ref="a.md", path=path, content="first")
    ledger: dict[str, dict[str, Any]] = {}
    for _run in range(3):
        _record_model_wait(ledger, raw)
    assert _model_waits(ledger, raw) == 3

    path.write_text("second")
    changed = SimpleNamespace(ref="a.md", path=path, content="second")

    assert _model_waits(ledger, changed) == 3
    _record_model_wait(ledger, changed)
    assert _model_waits(ledger, changed) == 4


@pytest.mark.parametrize("write_fails", [False, True], ids=["written", "write-fails-once"])
def test_a_model_that_dies_mid_run_leaves_the_page_to_compare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, write_fails: bool
) -> None:
    """It answers the first check of the run and stops during the classify call."""
    root, slow, raws = _model_down(tmp_path, monkeypatch, clock, warm=False, files=2)
    slow.down = False
    real_classify = librarian.tier2_classify

    def classify(*args: Any, **kwargs: Any) -> Any:
        slow.down = True
        return real_classify(*args, **kwargs)

    monkeypatch.setattr("athenaeum.librarian.tier2_classify", classify)
    real_write = stuck_ledger.write_uncompared_names
    attempts: list[int] = []

    def write(*args: Any, **kwargs: Any) -> bool:
        attempts.append(1)
        if write_fails and len(attempts) == 1:
            raise OSError("disk full")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(stuck_ledger, "write_uncompared_names", write)
    stats: dict[str, Any] = {}

    _compile(root, out_run_stats=stats)

    assert [r.exists() for r in raws] == [False, True]
    assert len(stats["deferred_refs"]) == 1
    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(storage.load_config(root), root)
        assert len(stuck_ledger.load_uncompared_names(store)) == 1


@pytest.mark.parametrize("value", ["2", None, [1]])
def test_a_release_count_that_is_no_number_counts_as_none(value: Any) -> None:
    assert librarian._releases({"releases": value}) == 0


def test_two_new_pages_close_to_each_other_are_queued_once(tmp_path: Path) -> None:
    wiki = _wiki(tmp_path, ["Alpha Person"])
    _write_page(wiki, "new00001", "Delta P. Person")
    _write_page(wiki, "new00002", "Delta Person")
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
    embedder = Embedder(same={"delta p. person": "delta person"})

    with storage.acting_as(RequestContext.system("cli")):
        stuck_ledger.write_uncompared_names(
            store, {"new00001": {"name": "x"}, "new00002": {"name": "y"}}
        )
        counts = queue_uncompared_names(store, embedder=embedder)

    assert counts == {"compared": 2, "queued": 1, "waiting": 0}


def test_a_model_down_over_an_empty_wiki_defers_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, _slow, raws = _model_down(tmp_path, monkeypatch, clock, warm=False, pages=0)
    (root / "wiki").mkdir(exist_ok=True)
    calls = _counted_classify(monkeypatch)
    stats: dict[str, Any] = {}

    _compile(root, out_run_stats=stats)

    assert calls[0] == 0
    assert raws[0].exists()
    assert len(stats["deferred_refs"]) == 1


def test_a_structured_record_after_the_model_died_is_not_noted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """It needed no name check, so no later comparison is owed for it."""
    root, slow, raws = _model_down(tmp_path, monkeypatch, clock, warm=False, files=2)
    raws[1].write_text(
        "---\nuid: rec00001\ntype: person\nname: Structured Person\n---\n\nA record.\n"
    )
    slow.down = False
    real_classify = librarian.tier2_classify

    def classify(*args: Any, **kwargs: Any) -> Any:
        slow.down = True
        return real_classify(*args, **kwargs)

    monkeypatch.setattr("athenaeum.librarian.tier2_classify", classify)

    _compile(root)

    assert [r.exists() for r in raws] == [False, False]
    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(storage.load_config(root), root)
        noted = stuck_ledger.load_uncompared_names(store)
    assert [entry["name"] for entry in noted.values()] == ["Delta Person"]


def test_the_late_name_check_stops_at_the_run_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, _slow, raws = _cold_tick_setup(tmp_path, monkeypatch, clock, pages=400, files=0)
    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(storage.load_config(root), root)
        stuck_ledger.write_uncompared_names(store, {"uid00000": {"name": "Existing Person 0"}})
    began = clock.now

    _compile(root, max_runtime=150)

    # Two batches of 100 s, not the seven that 400 names take.
    assert clock.now - began < 300
    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(storage.load_config(root), root)
        assert list(stuck_ledger.load_uncompared_names(store)) == ["uid00000"]


def test_no_pending_correction_means_no_entity_index(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    (tmp_path / "raw").mkdir()

    def load() -> Any:
        pytest.fail("the index was loaded with nothing to correct")

    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
        summary = run_correction_phase(
            raw_store=store,
            wiki_store=store,
            knowledge_store=store,
            index=load,
            config=None,
            escalate_one=lambda result, outcome: True,
            cache_dir=tmp_path / "cache",
        )

    assert summary["batches_processed"] == 0


def test_the_reference_fallback_is_embedded_ahead_though_undeclared() -> None:
    pages = {"person": [("u1", "Alpha", None)], "reference": [("u2", "Delta Note", None)]}
    index = SimpleNamespace(pages_of_type=lambda kind: pages.get(kind, []))

    assert _create_name_texts(index, ["person"]) == ["alpha", "delta note"]
    assert _create_name_texts(index, ["reference", "person"]) == ["delta note", "alpha"]


def test_the_registry_from_the_index_scan_is_the_one_read_from_disk(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "p1.md").write_text(
        "---\nuid: p1\ntype: person\nname: Alpha Person\naliases: [Al, '']\n---\n"
    )
    (wiki / "p2.md").write_text("---\nuid: p2\nmetadata:\n  type: person\nname: Al\n---\n")
    (wiki / "nouid.md").write_text("---\ntype: person\nname: No Uid\n---\n")
    (wiki / "co.md").write_text("---\nuid: c1\ntype: company\nname: A Company\n---\n")
    (wiki / "_p3.md").write_text("---\nuid: p3\ntype: person\nname: Engine File\n---\n")
    seen: list[Any] = []

    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
        storage.load_entity_index(
            store,
            reader=storage.content_reader_for(tmp_path),
            observe=lambda path, record: seen.append((path, record)),
        )
        read = PersonRegistry(wiki)
        shared = PersonRegistry(wiki, records=seen)

    assert dict(shared.items()) == dict(read.items())
    assert len(shared) == len(read) == 2
    assert dict(PersonRegistry(tmp_path / "elsewhere", records=seen).items()) == {}


def test_finalize_names_each_of_its_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root, _slow, _raws = _cold_tick_setup(tmp_path, monkeypatch, clock, pages=2, files=0)
    caplog.set_level(logging.INFO, logger="athenaeum")

    _compile(root)

    for name in ("anchor-and-push", "page-size-scan", "merge-revalidation", "backlog-advisory"):
        assert f"step finalize/{name} done: wall=" in caplog.text


def test_a_run_keeps_and_uses_the_start_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, _slow, raws = _cold_tick_setup(tmp_path, monkeypatch, clock, pages=3, files=2)
    used: list[type] = []
    real = librarian._excluded_index

    def excluded(ctx: Any, contacts: Path) -> Any:
        used.append(type(real(ctx, contacts)))
        return real(ctx, contacts)

    monkeypatch.setattr(librarian, "_excluded_index", excluded)

    _compile(root, max_files=1)

    assert list((tmp_path / "cache" / "entity-index").glob("*.json"))
    assert [t.__name__ for t in used] == ["CachedExcludedRecordIndex"]


def test_only_the_first_file_is_matched_before_a_model_known_down_puts_files_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, _slow, _raws = _model_down(tmp_path, monkeypatch, clock, warm=False, files=3)
    matched: list[str] = []
    real = librarian.tier1_programmatic_match

    def match(raw: Any, *args: Any, **kwargs: Any) -> Any:
        matched.append(raw.ref)
        return real(raw, *args, **kwargs)

    monkeypatch.setattr("athenaeum.librarian.tier1_programmatic_match", match)

    _compile(root)

    assert len(matched) == 1
    assert [e["model_waits"] for e in _stuck_entries(root)] == [1, 1, 1]


def test_a_file_the_deadline_cut_off_gets_no_wait_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    root, _slow, _raws = _model_down(tmp_path, monkeypatch, clock, warm=False, files=3)
    real = librarian._record_model_wait

    def counted(ledger: dict[str, dict[str, Any]], raw: Any) -> None:
        real(ledger, raw)
        clock.now += 10_000

    monkeypatch.setattr(librarian, "_record_model_wait", counted)
    stats: dict[str, Any] = {}

    _compile(root, max_runtime=1_000, out_run_stats=stats)

    assert [e["model_waits"] for e in _stuck_entries(root)] == [1]
    assert len(stats["deferred_refs"]) == 3


@pytest.mark.parametrize("elsewhere", [False, True], ids=["wiki", "another-folder"])
def test_a_run_ends_with_the_stores_people_in_the_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, elsewhere: bool
) -> None:
    root, _slow, _raws = _cold_tick_setup(tmp_path, monkeypatch, clock, pages=3)
    expected = ["uid00000", "uid00001", "uid00002"]
    if elsewhere:
        with (root / "athenaeum.yaml").open("a") as settings:
            settings.write("\nperson_registry:\n  root: people\n")
        _write_page(root / "people", "far00000", "Far Person")
        expected = ["far00000"]
    built: list[Any] = []
    real = librarian.PersonRegistry

    def registry(*args: Any, **kwargs: Any) -> Any:
        built.append(real(*args, **kwargs))
        return built[-1]

    monkeypatch.setattr(librarian, "PersonRegistry", registry)

    _compile(root)

    assert built
    assert all(built[-1].get_by_uid(uid) is not None for uid in expected)
    if elsewhere:
        assert built[-1].get_by_uid("uid00000") is None
