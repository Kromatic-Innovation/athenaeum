# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3857: the dedupe and supersession-enactment writers run under an open store.

One test per entry point and writer. ``athenaeum dedupe persons --apply`` reaches the
person merge (``dedupe.py``). ``athenaeum dedupe wiki-pages`` and the librarian's
``_run_wiki_dedup_phase`` reach the comparator's verdict effects (``verdict_effects.py``),
the supersession enactment (``supersession.py``) and the reasoning-tier decision log
(``reasoning_tiers.py``). Each test drives the real entry point on a fresh knowledge root
inside ``record_unbound_writes``, asserts the write happened, and asserts no write site of
the group's modules took the unbound branch. Only the embedder and the model client are
stubbed; the clustering, comparison and enactment code is the real code.
"""

from __future__ import annotations

import contextlib
import gc
import json
import os
import traceback
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from athenaeum.cli import main
from athenaeum.storage import facade as facade_mod
from athenaeum.storage.runlock import RunLock
from tests import unbound_writes
from tests.store_support import scratch_store
from tests.unbound_writes import record_unbound_writes

_GROUP = (
    "dedupe.py",
    "reasoning_tiers.py",
    "supersession.py",
    "verdict_effects.py",
)

_AUTO_ON = {"librarian": {"auto_supersession_enabled": True}}
_T1_ON = {"librarian": {"reasoning_tier_auditing_enabled": True}}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The recorder watches put/delete/erase; this group also appends."""
    monkeypatch.setattr(unbound_writes, "WRITE_OPS", unbound_writes.WRITE_OPS | {"append"})
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path.with_name(tmp_path.name + "-cache")))
    monkeypatch.delenv("ATHENAEUM_AUTO_SUPERSESSION_ENABLED", raising=False)
    monkeypatch.delenv("ATHENAEUM_REASONING_TIER_AUDITING_ENABLED", raising=False)


def _assert_bound(writes: Any) -> None:
    assert not writes.from_modules(*_GROUP), writes.describe()


def _settle(root: Path) -> None:
    """Drop the stores that set-up code opened, and prove none is left on *root*.

    A live store on the root would make the entry point look bound without it opening
    one, so the entry point must be the only thing that does.
    """
    facade_mod._RETAINED.clear()
    gc.collect()
    live = [f for f in facade_mod._OPEN_FACADES if facade_mod._is_root_of(f, str(root))]
    assert not live, f"set-up left {len(live)} live store(s) on {root}"


@contextlib.contextmanager
def _store_openings() -> Iterator[list[tuple[tuple[str, str], ...]]]:
    """Record the production call stack of every store opened inside the block, in order.

    Other code on these paths opens a store later on its own (the wiki-page pass asks for
    a content reader, which opens one), so "a store is live at the write" does not show
    that the entry point opened it. What does: the FIRST store opened came from the
    entry point's own frame, before any of that code ran.
    """
    seen: list[tuple[tuple[str, str], ...]] = []
    original = facade_mod.StorageFacade.__init__

    def spy(self: Any, *args: Any, **kwargs: Any) -> None:
        frames = traceback.extract_stack()[:-1]
        seen.append(
            tuple(
                (frame.filename.split(_SRC, 1)[1], frame.name)
                for frame in frames
                if _SRC in frame.filename
            )
        )
        original(self, *args, **kwargs)

    with patch.object(facade_mod.StorageFacade, "__init__", spy):
        yield seen


_SRC = os.sep + os.path.join("src", "athenaeum") + os.sep


#: Frames between a caller and the facade constructor: opening helpers, not callers.
_OPENING_HELPERS = ("storage/facade.py", "storage/__init__.py", "store_decisions.py")


def _assert_opened_by(seen: list[tuple[tuple[str, str], ...]], entry: tuple[str, str]) -> None:
    """The first store opened on the run was asked for by *entry* itself.

    The caller of the opening helpers is the last frame left once those are dropped; it is
    the entry point when the entry point opens the store, and some deeper function when
    the store is only opened later by code the entry point calls.
    """
    assert seen, "no store was opened"
    callers = [frame for frame in seen[0] if frame[0] not in _OPENING_HELPERS]
    assert callers[-1] == entry, f"first store opened by {callers[-1]}, not by {entry}"


def _identical_embed(texts: list[str]) -> list[list[float]]:
    """Every chunk to one unit vector: every page lands in one cohesive cluster."""
    return [[1.0, 0.0] for _ in texts]


def _client(relation: str, passages: list[str] | None = None) -> MagicMock:
    """A model client whose every call answers with the same comparator payload."""
    payload = json.dumps(
        {
            "content_relation": relation,
            "conflicting_passages": passages or [],
            "predicate_a": "a-predicate",
            "predicate_b": "b-predicate",
            "rationale": "test rationale",
        }
    )
    client = MagicMock()
    response = MagicMock()
    response.content = [MagicMock(text=payload)]
    client.messages.create.return_value = response
    return client


def _config_file(root: Path, **librarian: bool) -> None:
    """Switch librarian settings on in the root's own ``athenaeum.yaml`` (what the CLI reads)."""
    lines = ["librarian:"] + [f"  {k}: {str(v).lower()}" for k, v in librarian.items()]
    (root / "athenaeum.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _page(wiki: Path, filename: str, frontmatter: str, body: str) -> Path:
    wiki.mkdir(parents=True, exist_ok=True)
    path = wiki / filename
    path.write_text(f"---\n{frontmatter}---\n{body}\n", encoding="utf-8")
    return path


def _duplicate_pages(root: Path) -> Path:
    wiki = root / "wiki"
    for i in range(2):
        _page(
            wiki,
            f"dup-{i}.md",
            f"name: dup-{i}\ntype: concept\n",
            "Shared identical body text for the open-store fixture.",
        )
    return wiki


# Subject, scope and valid-time held equal, so no separator dimension is unknown and the
# comparator settles the pair as a contradiction rather than underdetermined.
_SAME_COORDS = (
    "subject: acme-corp\nclaimed_scope: engineering\n"
    'valid_from: "2026-01-01"\nvalid_until: "2026-12-31"\n'
)


def _supersession_pages(root: Path) -> tuple[Path, Path]:
    """A newer and an older page by one asserter: the contradiction auto-supersedes."""
    wiki = root / "wiki"
    asserter = "asserter:\n  type: person\n  iss: https://accounts.example.com\n  sub: alice\n"
    winner = _page(
        wiki,
        "winner-page.md",
        "name: winner-page\ntype: concept\nclaim_kind: fact\n"
        + _SAME_COORDS
        + 'observed_at: "2026-06-01"\nrecorded_at: "2026-06-01T00:00:00+00:00"\n'
        + asserter,
        "the standing state is Y",
    )
    loser = _page(
        wiki,
        "loser-page.md",
        "name: loser-page\ntype: concept\nclaim_kind: fact\n"
        + _SAME_COORDS
        + 'observed_at: "2026-01-01"\nrecorded_at: "2026-01-01T00:00:00+00:00"\n'
        + asserter,
        "the standing state is X",
    )
    return winner, loser


_CONTRADICTION = ["the standing state is Y", "the standing state is X"]


def _cli_wiki_pages(root: Path, client: MagicMock) -> int:
    with (
        patch("athenaeum.wiki_dedupe.embed_texts", _identical_embed),
        patch("athenaeum.provider.build_llm_client", return_value=client),
    ):
        return main(["dedupe", "wiki-pages", "--path", str(root)])


def _phase_ctx(root: Path) -> Any:
    """The run context :func:`athenaeum.librarian.run` hands the phase, built before
    the recording starts: ``run()`` is given its store by its caller, so the store the
    context carries is not one the phase opens (athenaeum#3919)."""
    from tests.test_librarian_run_phases import _make_ctx

    return _make_ctx(root.parent, knowledge_root=root, wiki_root=root / "wiki")


def _librarian_phase(ctx: Any, client: MagicMock, config: dict[str, Any]) -> None:
    from athenaeum.librarian import _run_wiki_dedup_phase

    root = ctx.knowledge_root
    ctx.config = config
    with RunLock(root) as lock:
        ctx.lock = lock
        with (
            patch("athenaeum.wiki_dedupe.embed_texts", _identical_embed),
            patch("athenaeum.librarian.build_llm_client", return_value=client),
        ):
            assert _run_wiki_dedup_phase(ctx) is None
    # The swallowed-exception path would hide a refusal: the phase must have decided pairs.
    assert ctx.wiki_dedup_comparator_summary is not None


def _knowledge(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    root.mkdir()
    return root


# --- dedupe persons --apply: dedupe._perform_merge, dedupe.rewrite_references -----------


def _person(wiki: Path, uid: str, name: str, body: str = "") -> Path:
    path = wiki / f"{uid}-{name.lower().replace(' ', '-')}.md"
    path.write_text(
        f"---\nuid: {uid}\ntype: person\nname: {name}\napollo_id: apo-1\n---\n\n"
        f"{body}Body for {name}.\n",
        encoding="utf-8",
    )
    return path


def test_dedupe_persons_apply_merges_and_rewrites_references_bound(tmp_path: Path) -> None:
    from athenaeum.dedupe import DuplicatePair, pairs_to_yaml

    root = _knowledge(tmp_path)
    wiki = root / "wiki"
    wiki.mkdir()
    canonical = _person(wiki, "11111111", "Carol Canon")
    absorbed = _person(wiki, "22222222", "Carol C")
    referrer = wiki / "note.md"
    referrer.write_text("---\nname: note\ntype: concept\n---\nSee [[22222222]].\n", "utf-8")
    report = tmp_path / "pairs.yaml"
    report.write_text(
        pairs_to_yaml(
            [
                DuplicatePair(
                    canonical_uid="11111111",
                    absorbed_uid="22222222",
                    match_signal="apollo_id",
                    canonical_path=str(canonical),
                    absorbed_path=str(absorbed),
                )
            ]
        ),
        "utf-8",
    )
    _settle(root)
    argv = [
        "dedupe",
        "persons",
        "--apply",
        "--without-history",
        "--knowledge-root",
        str(wiki.parent),
        "--wiki-root",
        str(wiki),
        "--from",
        str(report),
    ]
    with record_unbound_writes() as writes, _store_openings() as opened:
        assert main(argv) == 0
    _assert_opened_by(opened, ("_cmd_curate.py", "cmd_dedupe"))
    assert not absorbed.exists()  # _perform_merge: delete
    assert "merged_from" in canonical.read_text("utf-8")  # _perform_merge: put
    assert "[[11111111]]" in referrer.read_text("utf-8")  # rewrite_references: put
    _assert_bound(writes)


# --- dedupe wiki-pages / librarian wiki-dedup phase ---------------------------------------


def test_cli_wiki_pages_writes_fold_evidence_bound(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    wiki = _duplicate_pages(root)
    _settle(root)
    with record_unbound_writes() as writes, _store_openings() as opened:
        assert _cli_wiki_pages(root, _client("equivalent")) == 0
    _assert_opened_by(opened, ("_cmd_curate.py", "_cmd_dedupe_wiki_pages"))
    assert list((wiki / "_fold_evidence").glob("*.md"))  # write_fold_evidence: put
    _assert_bound(writes)


def test_librarian_phase_writes_fold_evidence_bound(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    wiki = _duplicate_pages(root)
    _settle(root)
    ctx = _phase_ctx(root)
    with record_unbound_writes() as writes, _store_openings() as opened:
        _librarian_phase(ctx, _client("equivalent"), {})
    _assert_opened_by(opened, ("librarian.py", "_run_wiki_dedup_phase"))
    assert list((wiki / "_fold_evidence").glob("*.md"))  # write_fold_evidence: put
    _assert_bound(writes)


def test_cli_wiki_pages_flags_a_queued_contradiction_bound(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    winner, loser = _supersession_pages(root)
    _settle(root)
    with record_unbound_writes() as writes, _store_openings() as opened:
        assert _cli_wiki_pages(root, _client("conflicting", _CONTRADICTION)) == 0
    _assert_opened_by(opened, ("_cmd_curate.py", "_cmd_dedupe_wiki_pages"))
    for page in (winner, loser):  # _rewrite_frontmatter: put (write_contested_flag)
        assert "contradiction-flagged" in page.read_text("utf-8")
    _assert_bound(writes)


def test_librarian_phase_flags_a_queued_contradiction_bound(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    winner, loser = _supersession_pages(root)
    _settle(root)
    ctx = _phase_ctx(root)
    with record_unbound_writes() as writes, _store_openings() as opened:
        _librarian_phase(ctx, _client("conflicting", _CONTRADICTION), {})
    _assert_opened_by(opened, ("librarian.py", "_run_wiki_dedup_phase"))
    for page in (winner, loser):  # _rewrite_frontmatter: put (write_contested_flag)
        assert "contradiction-flagged" in page.read_text("utf-8")
    _assert_bound(writes)


def test_cli_wiki_pages_enacts_a_supersession_bound(tmp_path: Path) -> None:
    from athenaeum.supersession import read_supersession_records

    root = _knowledge(tmp_path)
    _config_file(root, auto_supersession_enabled=True)
    _winner, loser = _supersession_pages(root)
    _settle(root)
    with record_unbound_writes() as writes, _store_openings() as opened:
        assert _cli_wiki_pages(root, _client("conflicting", _CONTRADICTION)) == 0
    _assert_opened_by(opened, ("_cmd_curate.py", "_cmd_dedupe_wiki_pages"))
    assert "superseded_by" in loser.read_text("utf-8")  # enact_supersession: put
    with scratch_store(root) as store:
        assert [r["action"] for r in read_supersession_records(store)] == ["applied"]
    _assert_bound(writes)


def test_librarian_phase_enacts_a_supersession_bound(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _winner, loser = _supersession_pages(root)
    _settle(root)
    ctx = _phase_ctx(root)
    with record_unbound_writes() as writes, _store_openings() as opened:
        _librarian_phase(ctx, _client("conflicting", _CONTRADICTION), _AUTO_ON)
    _assert_opened_by(opened, ("librarian.py", "_run_wiki_dedup_phase"))
    assert "superseded_by" in loser.read_text("utf-8")  # enact_supersession: put
    _assert_bound(writes)


def test_cli_wiki_pages_logs_the_reasoning_tier_decision_bound(tmp_path: Path) -> None:
    from athenaeum.reasoning_tiers import default_reasoning_tier_log_path

    root = _knowledge(tmp_path)
    _config_file(root, reasoning_tier_auditing_enabled=True)
    _duplicate_pages(root)
    _settle(root)
    with record_unbound_writes() as writes, _store_openings() as opened:
        assert _cli_wiki_pages(root, _client("equivalent")) == 0
    _assert_opened_by(opened, ("_cmd_curate.py", "_cmd_dedupe_wiki_pages"))
    with scratch_store(root) as store:
        log = default_reasoning_tier_log_path(store)
    assert log.is_file() and log.read_text("utf-8").strip()  # _append_jsonl_line: append
    _assert_bound(writes)


def test_librarian_phase_logs_the_reasoning_tier_decision_bound(tmp_path: Path) -> None:
    from athenaeum.reasoning_tiers import default_reasoning_tier_log_path

    root = _knowledge(tmp_path)
    _duplicate_pages(root)
    _settle(root)
    ctx = _phase_ctx(root)
    with record_unbound_writes() as writes, _store_openings() as opened:
        _librarian_phase(ctx, _client("equivalent"), _T1_ON)
    _assert_opened_by(opened, ("librarian.py", "_run_wiki_dedup_phase"))
    with scratch_store(root) as store:
        log = default_reasoning_tier_log_path(store)
    assert log.is_file() and log.read_text("utf-8").strip()  # _append_jsonl_line: append
    _assert_bound(writes)
