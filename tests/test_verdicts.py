# SPDX-License-Identifier: Apache-2.0
"""Tests for the verdict ledger with justification basis (issue athenaeum#712)."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.storage.runlock import RunLock
from athenaeum.verdicts import (
    Basis,
    BranchEpochState,
    EpochWaveInProgress,
    LockNotHeld,
    VerdictEntry,
    append_verdict,
    build_verdict_entry,
    can_authorize_auto_operation,
    close_wave,
    compact,
    content_hash,
    duty_cycle,
    ensure_ledger_initialized,
    get_verdict_status,
    ledger_count,
    list_by_verdict,
    lookup_pair,
    make_pair_key,
    mark_pairs_stale,
    note_run_night,
    open_epoch,
    page_id_for_path,
    record_pair_decision,
    refuse_if_erasure_class,
    select_stale_for_authority_revoked,
    select_stale_for_changed_page,
    select_stale_for_comparator_epoch_bump,
    select_stale_for_coordinate_challenged,
    select_stale_for_dimension_change,
    select_stale_for_tree_epoch_bump,
    show_one_pair,
    show_stale,
)


def _basis(**overrides) -> Basis:
    defaults = dict(
        content_hashes=["hash-a", "hash-b"],
        coords=["engagement:1", "engagement:2"],
        coord_origins={"engagement": "answer:q_1"},
        registry_epoch=1,
        tree_epoch=1,
        authority_basis="implicit-superuser",
        predicate_instrument=["status", "status"],
        comparator_version="v1.gate2",
    )
    defaults.update(overrides)
    return Basis(**defaults)


def _entry(
    id_a: str = "alpha",
    id_b: str = "beta",
    *,
    verdict: str = "duplicate",
    at: str = "2026-08-01",
    **basis_overrides,
) -> VerdictEntry:
    return build_verdict_entry(
        id_a,
        id_b,
        verdict,
        basis=_basis(**basis_overrides),
        at=at,
        decided_by="comparator",
    )


def _write_page(path: Path, *, name: str, body: str = "body text\n", extra: str = "") -> None:
    path.write_text(
        f"---\nname: {name}\ntype: feedback\n{extra}---\n{body}",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Content hashing — claim content only
# ---------------------------------------------------------------------------


class TestContentHash:
    def test_content_hash_excludes_system_metadata(self) -> None:
        """Issue athenaeum#712 AC: writing system metadata leaves the hash unchanged."""
        before = "---\nname: alpha\ntype: feedback\n---\nsome claim text\n"
        after = (
            "---\n"
            "name: alpha\n"
            "type: feedback\n"
            "coords: [1, 2]\n"
            "breadcrumbs: [a, b]\n"
            "predicate: is-a\n"
            "tier: 3\n"
            "---\n"
            "some claim text\n"
        )
        assert content_hash(before) == content_hash(after)

    def test_content_hash_excludes_raised_from_block(self) -> None:
        """athenaeum#2799: the raised_from block, and its seq/watch, are not content."""
        block = (
            "raised_from:\n  v: 1\n  raise_id: rs_k3v9t2hq8m4xw7pd5n6b\n"
            "  seq: 1\n  watch: {watch}\n"
        )
        a = "---\nname: alpha\n---\nsome claim text\n"
        b = "---\nname: alpha\n" + block.format(watch="active") + "---\nsome claim text\n"
        c = "---\nname: alpha\n" + block.format(watch="lapsed") + "---\nsome claim text\n"
        assert content_hash(a) == content_hash(b) == content_hash(c)

    def test_content_hash_still_sees_content_under_raised_from(self) -> None:
        block = "raised_from:\n  v: 1\n"
        a = "---\nname: alpha\n" + block + "---\nbody one\n"
        b = "---\nname: alpha\n" + block + "---\nbody two\n"
        assert content_hash(a) != content_hash(b)

    def test_content_hash_pinned_for_page_without_raised_from(self) -> None:
        page = "---\nname: alpha\ntype: feedback\n---\nsome claim text\n"
        assert content_hash(page) == (
            "5a08ad7389f6519453d2e3a2b42179612ead8ab2667e0215a841b0b6a461d5c5"
        )

    def test_content_hash_changes_on_body_change(self) -> None:
        a = "---\nname: alpha\n---\nbody one\n"
        b = "---\nname: alpha\n---\nbody two\n"
        assert content_hash(a) != content_hash(b)

    def test_content_hash_changes_on_claim_metadata_change(self) -> None:
        a = "---\nname: alpha\ntype: feedback\n---\nbody\n"
        b = "---\nname: alpha\ntype: reference\n---\nbody\n"
        assert content_hash(a) != content_hash(b)

    def test_content_hash_unchanged_for_existing_all_string_page(self) -> None:
        """Pins the hash of an all-str/int/float frontmatter page to a literal.

        Computed against `content_hash` BEFORE issue athenaeum#1281's fix
        (adding a ``default=`` fallback to the internal ``json.dumps`` call).
        That fallback is only ever invoked for values the encoder would
        otherwise reject, so any page whose frontmatter was already fully
        JSON-native (as this one is) takes the identical code path today —
        this must never change, or every already-recorded verdict in the
        athenaeum#712 ledger keyed off the old hash silently invalidates.
        """
        page = "---\nname: alpha\ntype: feedback\n---\nsome claim text\n"
        assert (
            content_hash(page)
            == "5a08ad7389f6519453d2e3a2b42179612ead8ab2667e0215a841b0b6a461d5c5"
        )

    def test_content_hash_unquoted_iso_date_does_not_raise(self) -> None:
        """Issue athenaeum#1281: unquoted ISO-date frontmatter used to raise TypeError.

        PyYAML parses an unquoted ``created: 2026-08-25`` as a
        :class:`datetime.date`, which the old bare ``json.dumps(...)`` call
        (no ``default=``) could not encode.

        Pins the literal digest, not just ``isinstance``/``len`` — review
        F1 on athenaeum#1301: a bare ``isinstance(h, str) and len(h) == 64``
        assertion cannot see ``_json_default`` collapsing to
        ``return str(value)`` (dropping ``isoformat()``), because for a
        ``date`` value ``str(value) == value.isoformat()`` already. The
        companion datetime test below is the one that actually catches that
        mutant, since ``str(datetime)`` and ``datetime.isoformat()`` differ.
        Mutation-verified: reverting ``_json_default`` to ``return
        str(value)`` leaves this test green but reds
        ``test_content_hash_unquoted_datetime_does_not_raise``.
        """
        page = "---\nname: alpha\ncreated: 2026-08-25\n---\nsome claim text\n"
        h = content_hash(page)
        assert h == "e55833fd0b2e1a938ae0b8096261e3d6327f70c24a7e55682b05f60819f1614e"

    def test_content_hash_unquoted_datetime_does_not_raise(self) -> None:
        """Same defect, ``datetime.datetime`` variant (full ISO timestamp).

        Pins the literal digest (review F1 on athenaeum#1301). This is the
        test that turns red under the ``_json_default`` mutant described
        above: ``datetime.isoformat()`` gives ``2026-08-25T18:17:02+00:00``,
        ``str(datetime)`` gives ``2026-08-25 18:17:02+00:00`` (space instead
        of ``T``) — a silent hash change for every datetime-bearing page,
        invalidating its athenaeum#712 ledger entries with nothing failing,
        if that mutant ever landed as a "simplification". Mutation-verified
        directly: applying the mutant reds this test; reverting it passes.
        """
        page = "---\nname: alpha\nupdated: 2026-08-25T18:17:02Z\n---\nbody\n"
        h = content_hash(page)
        assert h == "b6601956ee9f67b2eec6e66a6f1b0c1458561fe70b0b8f0efe45c3d1774e942a"

    def test_content_hash_pure_within_one_process(self) -> None:
        """Same logical page hashes identically on repeated calls in one process.

        Renamed from ``test_content_hash_stable_across_runs`` (review F3 on
        athenaeum#1301): two calls in the same interpreter share one
        ``PYTHONHASHSEED``, so this checks in-process purity, not stability
        *across* runs/processes. The ``str()`` catch-all in
        ``_json_default`` is NOT guaranteed deterministic across processes
        for unordered collection types (e.g. ``!!set``) — see that
        function's docstring — but no such value is reachable in the live
        corpus today, so there is nothing to pin here beyond purity.
        """
        page = "---\nname: alpha\ncreated: 2026-08-25\n---\nsome claim text\n"
        assert content_hash(page) == content_hash(page)

    def test_content_hash_unquoted_and_quoted_date_agree(self) -> None:
        """A bare ISO date and the same value explicitly quoted are the same
        claim content and hash identically — the YAML implicit tag is not
        part of the logical content.
        """
        unquoted = "---\nname: alpha\ncreated: 2026-08-25\n---\nbody\n"
        quoted = '---\nname: alpha\ncreated: "2026-08-25"\n---\nbody\n'
        assert content_hash(unquoted) == content_hash(quoted)


class TestMakePairKey:
    def test_order_independent(self) -> None:
        assert make_pair_key("alpha", "beta") == make_pair_key("beta", "alpha")

    def test_stable_shape(self) -> None:
        assert make_pair_key("beta", "alpha") == "alpha+beta"


class TestPageIdForPath:
    """Issue athenaeum#1484: ``page_id_for_path`` derived a pair-member id
    from the bare filename stem, discarding the directory -- two same-stem
    pages in different directories collided onto one id, and
    ``make_pair_key`` builds ledger pair-keys from those ids."""

    def test_default_is_unchanged_bare_stem_slug(self, tmp_path: Path) -> None:
        """No *root* supplied -> byte-identical to this function's
        pre-athenaeum#1484 behavior. This is deliberate, not incidental:
        cluster_comparator's adapter and scope_resolution's ``refines:``
        matching both pin this exact shape (see their own test suites), so
        the default must never move out from under them."""
        page = tmp_path / "sub" / "project_widget.md"
        page.parent.mkdir(parents=True)
        page.write_text("claim", encoding="utf-8")
        assert page_id_for_path(page) == "project-widget"

    def test_same_stem_different_directories_collide_without_root(
        self, tmp_path: Path
    ) -> None:
        """Reproduces the bug exactly as filed: two pages sharing a stem in
        different directories, called the old (no-*root*) way, still
        collide onto one id -- pinning that the fix is *root*-gated, not a
        change to the unqualified default."""
        dir_a = tmp_path / "dir-a"
        dir_b = tmp_path / "dir-b"
        dir_a.mkdir()
        dir_b.mkdir()
        page_a = dir_a / "note.md"
        page_b = dir_b / "note.md"
        page_a.write_text("a", encoding="utf-8")
        page_b.write_text("b", encoding="utf-8")
        assert page_id_for_path(page_a) == page_id_for_path(page_b)

    def test_same_stem_different_directories_get_different_ids_and_pair_keys(
        self, tmp_path: Path
    ) -> None:
        """AC3: with *root* supplied, the same two same-stem pages from
        different directories get different ids AND different pair keys --
        the fix for the collision above."""
        wiki_root = tmp_path / "wiki"
        dir_a = wiki_root / "dir-a"
        dir_b = wiki_root / "dir-b"
        dir_a.mkdir(parents=True)
        dir_b.mkdir(parents=True)
        page_a = dir_a / "note.md"
        page_b = dir_b / "note.md"
        page_a.write_text("a", encoding="utf-8")
        page_b.write_text("b", encoding="utf-8")

        id_a = page_id_for_path(page_a, root=wiki_root)
        id_b = page_id_for_path(page_b, root=wiki_root)
        assert id_a != id_b

        scoped_pair = make_pair_key(id_a, id_b)
        # The pair key the OLD (no-root) ids would have produced -- a single
        # collapsed pair, exactly the bug athenaeum#1484 reports.
        unscoped_pair = make_pair_key(
            page_id_for_path(page_a), page_id_for_path(page_b)
        )
        assert unscoped_pair == "note+note"
        assert scoped_pair != unscoped_pair

    def test_page_directly_in_root_keeps_bare_stem_id(self, tmp_path: Path) -> None:
        """AC2 (ledger-rows-remain-readable route): a page with no
        intermediate directory under *root* gets the identical bare-stem id
        whether or not *root* is passed -- nothing about an unambiguous
        page's id moves, so every pre-existing ledger row for a flat corpus
        (the live corpus today, per the issue's own measurement) keeps
        reading and writing the same id."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        page = wiki_root / "topic.md"
        page.write_text("claim", encoding="utf-8")
        assert page_id_for_path(page, root=wiki_root) == page_id_for_path(page)

    def test_path_outside_root_falls_back_to_bare_stem(self, tmp_path: Path) -> None:
        """*root* is best-effort: a path that does not resolve under it must
        never raise -- a resolution edge case must not take down a
        merge-decision recording."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        elsewhere = tmp_path / "elsewhere" / "topic.md"
        elsewhere.parent.mkdir()
        elsewhere.write_text("claim", encoding="utf-8")
        assert page_id_for_path(elsewhere, root=wiki_root) == page_id_for_path(elsewhere)

    def test_pair_key_order_independent_with_scoped_ids(self, tmp_path: Path) -> None:
        """AC4: pair keys built from root-scoped (disambiguated) ids remain
        order-independent, same as the plain-slug case."""
        wiki_root = tmp_path / "wiki"
        dir_a = wiki_root / "dir-a"
        dir_b = wiki_root / "dir-b"
        dir_a.mkdir(parents=True)
        dir_b.mkdir(parents=True)
        page_a = dir_a / "note.md"
        page_b = dir_b / "note.md"
        page_a.write_text("a", encoding="utf-8")
        page_b.write_text("b", encoding="utf-8")

        id_a = page_id_for_path(page_a, root=wiki_root)
        id_b = page_id_for_path(page_b, root=wiki_root)
        assert make_pair_key(id_a, id_b) == make_pair_key(id_b, id_a)


class TestPageIdForPathTruncationCollision:
    """Issue athenaeum#1677 follow-up: ``slugify``'s 60-char cap means a
    long ``root``-relative path (a real-corpus ``origin_scope`` is
    frequently 45-60+ chars on its own) can truncate away everything that
    would have disambiguated it, silently re-introducing a same-id
    collision worse than the bare-stem one *root* exists to fix."""

    def test_short_root_relative_path_id_is_unchanged(self, tmp_path: Path) -> None:
        """A root-relative path whose slug does NOT hit the cap must come
        out byte-identical to plain slugify output -- point 2 of the
        follow-up fix: existing short ledger ids must not move."""
        wiki_root = tmp_path / "wiki"
        scope_dir = wiki_root / "scope-x"
        scope_dir.mkdir(parents=True)
        page = scope_dir / "project_widget.md"
        page.write_text("claim", encoding="utf-8")

        # Pin the literal id: this is the exact id this path has always
        # produced (well under the 60-char cap, so no truncation logic is
        # even reached).
        assert page_id_for_path(page, root=wiki_root) == "scope-x-project-widget"

    def test_long_same_prefix_scopes_get_different_ids(self, tmp_path: Path) -> None:
        """Two long, same-prefix ``origin_scope``-shaped directories that
        would truncate to the identical 60-char slug now get DIFFERENT
        ids. Modeled on the real corpus collision (measured against the
        live corpus): multiple 55+ char scope names sharing a long common
        prefix, each holding a differently-named file, all collapsed onto
        one id under the pre-fix truncate-then-collide behavior.
        """
        wiki_root = tmp_path / "wiki"
        scope_a = "users-tristankromer-code-kromatic-project-good-reads-newslet"
        scope_b = "users-tristankromer-code-kromatic-project-good-reads-newsletx"
        dir_a = wiki_root / scope_a
        dir_b = wiki_root / scope_b
        dir_a.mkdir(parents=True)
        dir_b.mkdir(parents=True)
        page_a = dir_a / "hestia_lock_drops_silently.md"
        page_b = dir_b / "mailchimp_variate_test_size_manual_step.md"
        page_a.write_text("a", encoding="utf-8")
        page_b.write_text("b", encoding="utf-8")

        id_a = page_id_for_path(page_a, root=wiki_root)
        id_b = page_id_for_path(page_b, root=wiki_root)

        assert id_a != id_b
        assert len(id_a) <= 60
        assert len(id_b) <= 60

    def test_two_stems_in_the_same_long_scope_get_different_ids(
        self, tmp_path: Path
    ) -> None:
        """The within-scope case the live measurement flagged as the worse
        collision class: two DIFFERENT files in the SAME long scope
        directory must not collapse onto one id either."""
        wiki_root = tmp_path / "wiki"
        scope = "users-tristankromer-code-kromatic-project-good-reads-newslet"
        scope_dir = wiki_root / scope
        scope_dir.mkdir(parents=True)
        page_a = scope_dir / "hestia_lock_drops_silently.md"
        page_b = scope_dir / "MEMORY.md"
        page_a.write_text("a", encoding="utf-8")
        page_b.write_text("b", encoding="utf-8")

        id_a = page_id_for_path(page_a, root=wiki_root)
        id_b = page_id_for_path(page_b, root=wiki_root)

        assert id_a != id_b


# ---------------------------------------------------------------------------
# Schema round-trip
# ---------------------------------------------------------------------------


class TestSchemaRoundTrip:
    def test_verdict_entry_round_trips(self) -> None:
        entry = _entry()
        restored = VerdictEntry.from_dict(entry.to_dict())
        assert restored == entry

    def test_build_verdict_entry_rejects_bad_verdict(self) -> None:
        with pytest.raises(ValueError):
            build_verdict_entry(
                "a", "b", "not-a-real-verdict", basis=_basis(), decided_by="comparator"
            )

    def test_build_verdict_entry_requires_decided_by(self) -> None:
        with pytest.raises(ValueError):
            build_verdict_entry("a", "b", "duplicate", basis=_basis(), decided_by="")


# ---------------------------------------------------------------------------
# Single-appender: enforced via RunLock
# ---------------------------------------------------------------------------


class TestSingleAppenderEnforced:
    def test_append_without_acquired_lock_raises(self, tmp_path: Path) -> None:
        lock = RunLock(tmp_path)  # never acquired
        with pytest.raises(LockNotHeld):
            append_verdict(tmp_path / "wiki", _entry(), lock=lock)

    def test_append_with_acquired_lock_succeeds(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            path = append_verdict(wiki_root, _entry(), lock=lock)
        assert path.exists()

    def test_second_lock_on_same_root_is_held(self, tmp_path: Path) -> None:
        """End-to-end proof this reuses runlock's real mutual exclusion."""
        from athenaeum.storage.runlock import LockHeld

        lock1 = RunLock(tmp_path)
        lock1.acquire()
        try:
            lock2 = RunLock(tmp_path)
            with pytest.raises(LockHeld):
                lock2.acquire()
        finally:
            lock1.release()

    def test_compact_and_mark_stale_also_require_lock(self, tmp_path: Path) -> None:
        lock = RunLock(tmp_path)
        with pytest.raises(LockNotHeld):
            compact(tmp_path / "wiki", lock=lock)
        with pytest.raises(LockNotHeld):
            mark_pairs_stale(tmp_path / "wiki", {"a+b": "reason"}, lock=lock)


# ---------------------------------------------------------------------------
# Writer / reader / memoization
# ---------------------------------------------------------------------------


class TestWriteAndLookup:
    def test_lookup_pair_missing_is_none(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        assert lookup_pair(wiki_root, "alpha+beta") is None

    def test_lookup_pair_after_append(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        entry = _entry()
        with lock:
            append_verdict(wiki_root, entry, lock=lock)
        found = lookup_pair(wiki_root, entry.pair)
        assert found is not None
        assert found.verdict == "duplicate"

    def test_get_verdict_status_one_call(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        entry = _entry()
        with lock:
            append_verdict(wiki_root, entry, lock=lock)
        status = get_verdict_status(wiki_root, entry.pair)
        assert status == {
            "decided": True,
            "fresh": True,
            "verdict": "duplicate",
            "at": "2026-08-01",
            "stale_reason": None,
        }
        assert get_verdict_status(wiki_root, "nope+nothing")["decided"] is False

    def test_ledger_count_and_list_by_verdict(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            append_verdict(wiki_root, _entry("a", "b", verdict="duplicate"), lock=lock)
            append_verdict(wiki_root, _entry("c", "d", verdict="distinct"), lock=lock)
        assert ledger_count(wiki_root) == 2
        dup = list_by_verdict(wiki_root, verdict="duplicate")
        assert len(dup) == 1
        assert dup[0]["pair"] == "a+b"

    def test_show_one_pair_cli_helper(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        entry = _entry()
        with lock:
            append_verdict(wiki_root, entry, lock=lock)
        assert show_one_pair(wiki_root, entry.pair)["verdict"] == "duplicate"
        assert show_one_pair(wiki_root, "missing+pair") is None

    def test_show_stale_cli_helper(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            append_verdict(wiki_root, _entry("a", "b", verdict="duplicate"), lock=lock)
            append_verdict(wiki_root, _entry("c", "d", verdict="distinct"), lock=lock)
            mark_pairs_stale(wiki_root, {"a+b": "changed_page"}, lock=lock)
        stale = show_stale(wiki_root)
        assert [e["pair"] for e in stale] == ["a+b"]
        assert stale[0]["stale"] is True
        assert stale[0]["stale_reason"] == "changed_page"


# ---------------------------------------------------------------------------
# Ledger growth: linear in cluster-level dispositions, never quadratic
# ---------------------------------------------------------------------------


class TestLedgerGrowthLinear:
    def test_record_pair_decision_writes_exactly_one_verdict(self, tmp_path: Path) -> None:
        """Issue athenaeum#712 AC: no code path writes a verdict for a pair that
        was never a clustering candidate — a corpus of N pages with exactly
        ONE real proposal (2 sources) must produce exactly ONE verdict, never
        C(N, 2)."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir(parents=True)
        pages = []
        for i in range(6):
            p = wiki_root / f"page-{i}.md"
            _write_page(p, name=f"page-{i}")
            pages.append(p)

        lock = RunLock(tmp_path)
        with lock:
            result = record_pair_decision(
                wiki_root,
                source_a=str(pages[0]),
                source_b=str(pages[1]),
                verdict="duplicate",
                decided_by="pipeline:merge-approve",
                lock=lock,
            )
        assert result["ok"] is True
        # 6 pages -> C(6,2) = 15 possible pairs; only the ONE real
        # disposition may ever be recorded.
        assert ledger_count(wiki_root) == 1


class TestRecordPairDecisionScopedIds:
    """Issue athenaeum#1484, end to end: ``record_pair_decision`` passes
    ``root=wiki_root`` into ``page_id_for_path``, so two real pair
    decisions that share a same-stem page in different directories land as
    two distinct ledger rows instead of one silently overwriting/aliasing
    the other's verdict."""

    def test_same_stem_pages_in_different_directories_get_distinct_ledger_rows(
        self, tmp_path: Path
    ) -> None:
        wiki_root = tmp_path / "wiki"
        (wiki_root / "dir-a").mkdir(parents=True)
        (wiki_root / "dir-b").mkdir(parents=True)
        anchor = wiki_root / "anchor.md"
        note_a = wiki_root / "dir-a" / "note.md"
        note_b = wiki_root / "dir-b" / "note.md"
        _write_page(anchor, name="anchor")
        _write_page(note_a, name="note-a")
        _write_page(note_b, name="note-b")

        lock = RunLock(tmp_path)
        with lock:
            result_1 = record_pair_decision(
                wiki_root,
                source_a=str(anchor),
                source_b=str(note_a),
                verdict="duplicate",
                decided_by="pipeline:merge-approve",
                lock=lock,
            )
            result_2 = record_pair_decision(
                wiki_root,
                source_a=str(anchor),
                source_b=str(note_b),
                verdict="distinct",
                decided_by="pipeline:merge-reject",
                lock=lock,
            )

        assert result_1["ok"] is True
        assert result_2["ok"] is True
        # The bug as filed: bare-stem ids would key BOTH pairs as
        # "anchor+note", so the second write would silently overwrite (or
        # be read as) the first's verdict. Fixed, they must be two
        # different pair keys...
        assert result_1["pair"] != result_2["pair"]
        # ...and therefore two separate ledger rows, each still bearing its
        # own correct verdict.
        assert ledger_count(wiki_root) == 2
        row_1 = lookup_pair(wiki_root, result_1["pair"])
        row_2 = lookup_pair(wiki_root, result_2["pair"])
        assert row_1 is not None and row_1.verdict == "duplicate"
        assert row_2 is not None and row_2.verdict == "distinct"


# ---------------------------------------------------------------------------
# Compaction — live/history split
# ---------------------------------------------------------------------------


class TestCompaction:
    def test_compact_keeps_latest_moves_rest_to_history(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        older = _entry("a", "b", verdict="underdetermined", at="2026-06-01")
        newer = _entry("a", "b", verdict="duplicate", at="2026-08-01")
        with lock:
            append_verdict(wiki_root, older, lock=lock)
            append_verdict(wiki_root, newer, lock=lock)
            result = compact(wiki_root, lock=lock)
        assert result.moved_to_history == 1
        assert result.kept_live == 1
        live = lookup_pair(wiki_root, "a+b")
        assert live is not None
        assert live.verdict == "duplicate"
        from athenaeum.verdicts import read_history_entries

        history = read_history_entries(wiki_root)
        assert len(history) == 1
        assert history[0].verdict == "underdetermined"

    def test_compact_is_noop_on_already_compacted_corpus(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            append_verdict(wiki_root, _entry("a", "b"), lock=lock)
            first = compact(wiki_root, lock=lock)
            second = compact(wiki_root, lock=lock)
        assert first.partitions_rewritten == []  # single entry, nothing superseded
        assert second.moved_to_history == 0
        assert second.partitions_rewritten == []


# ---------------------------------------------------------------------------
# Targeted stale-marking — one test per rule
# ---------------------------------------------------------------------------


class TestStaleMarkingRules:
    def test_changed_content_hash_stale_marks_pair(self) -> None:
        entries = [_entry("alpha", "beta")]
        selected = select_stale_for_changed_page(
            entries, "alpha", new_content_hash="a-new-hash"
        )
        assert entries[0].pair in selected

    def test_unchanged_content_hash_does_not_stale_mark(self) -> None:
        entries = [_entry("alpha", "beta")]
        selected = select_stale_for_changed_page(
            entries, "alpha", new_content_hash="hash-a"  # matches basis.content_hashes[0]
        )
        assert selected == {}

    def test_dimension_retired_stale_marks_named_pairs(self) -> None:
        e1 = _entry("alpha", "beta")
        e1.assumed = ["engagement"]
        e2 = _entry("gamma", "delta")
        selected = select_stale_for_dimension_change(
            [e1, e2], "engagement", changed_ids=set()
        )
        assert e1.pair in selected
        assert e2.pair not in selected

    def test_dimension_change_stale_marks_by_changed_side(self) -> None:
        e1 = _entry("alpha", "beta")
        selected = select_stale_for_dimension_change(
            [e1], "engagement", changed_ids={"alpha"}
        )
        assert e1.pair in selected

    def test_coordinate_challenged_stale_marks_by_answer_id(self) -> None:
        e1 = _entry("alpha", "beta", coord_origins={"engagement": "answer:q_88"})
        e2 = _entry("gamma", "delta", coord_origins={"engagement": "answer:q_99"})
        selected = select_stale_for_coordinate_challenged([e1, e2], "answer:q_88")
        assert e1.pair in selected
        assert e2.pair not in selected

    def test_tree_epoch_bump_stale_marks_only_renamed_subtree(self) -> None:
        e1 = _entry("alpha", "beta", tree_epoch=1, coords=["scope:team-a/x", None])
        e2 = _entry("gamma", "delta", tree_epoch=1, coords=["scope:team-b/x", None])
        selected = select_stale_for_tree_epoch_bump([e1, e2], 2, ["scope:team-a"])
        assert e1.pair in selected
        assert e2.pair not in selected

    def test_authority_revoked_stale_marks_matching_basis(self) -> None:
        e1 = _entry("alpha", "beta", authority_basis="implicit-superuser")
        e2 = _entry("gamma", "delta", authority_basis="grant:someone-else")
        selected = select_stale_for_authority_revoked([e1, e2], "implicit-superuser")
        assert e1.pair in selected
        assert e2.pair not in selected

    def test_comparator_epoch_bump_stale_marks_only_its_branch(self) -> None:
        gate1 = _entry("alpha", "beta", comparator_version="v1.gate1")
        gate2 = _entry("gamma", "delta", comparator_version="v1.gate2")
        selected = select_stale_for_comparator_epoch_bump(
            [gate1, gate2], "v1.gate2", "v1.gate2-fix"
        )
        assert gate2.pair in selected
        assert gate1.pair not in selected

    def test_mark_pairs_stale_persists_and_is_side_effect_free_elsewhere(
        self, tmp_path: Path
    ) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir(parents=True)
        # A provenance-like sentinel file elsewhere under wiki_root, to prove
        # stale-marking never touches anything outside the ledger dir.
        sentinel = wiki_root / "_merge_provenance.jsonl"
        sentinel.write_text("untouched\n", encoding="utf-8")

        lock = RunLock(tmp_path)
        entry = _entry("alpha", "beta")
        with lock:
            append_verdict(wiki_root, entry, lock=lock)
            marked = mark_pairs_stale(wiki_root, {entry.pair: "content changed"}, lock=lock)
        assert marked == 1
        found = lookup_pair(wiki_root, entry.pair)
        assert found.stale is True
        assert found.stale_reason == "content changed"
        assert sentinel.read_text(encoding="utf-8") == "untouched\n"


class TestStaleAuthorization:
    """Issue athenaeum#712 AC: stale cannot authorize a NEW auto op; applied ops stand."""

    def test_fresh_verdict_can_authorize(self) -> None:
        assert can_authorize_auto_operation(_entry()) is True

    def test_stale_verdict_cannot_authorize(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        entry = _entry()
        with lock:
            append_verdict(wiki_root, entry, lock=lock)
            mark_pairs_stale(wiki_root, {entry.pair: "reason"}, lock=lock)
        stale_entry = lookup_pair(wiki_root, entry.pair)
        assert can_authorize_auto_operation(stale_entry) is False

    def test_marking_stale_does_not_touch_already_applied_state(self, tmp_path: Path) -> None:
        """Half 2: an already-applied operation (modeled here as an
        untouched sentinel file elsewhere in the wiki tree) is unaffected
        by a stale-mark call — it stands until a real re-comparison."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir(parents=True)
        applied_page = wiki_root / "merged-target.md"
        _write_page(applied_page, name="merged-target")
        before = applied_page.read_text(encoding="utf-8")

        lock = RunLock(tmp_path)
        entry = _entry()
        with lock:
            append_verdict(wiki_root, entry, lock=lock)
            mark_pairs_stale(wiki_root, {entry.pair: "reason"}, lock=lock)
        assert applied_page.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# Epoch registry — no-overlapping-wave guard + duty cycle
# ---------------------------------------------------------------------------


class TestEpochRegistry:
    def test_open_epoch_then_reopen_without_close_raises(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            open_epoch(wiki_root, "gate2", "v1.gate2", lock=lock)
            with pytest.raises(EpochWaveInProgress):
                open_epoch(wiki_root, "gate2", "v1.gate2-fix", lock=lock)

    def test_close_wave_then_reopen_succeeds(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            open_epoch(wiki_root, "gate2", "v1.gate2", lock=lock)
            close_wave(wiki_root, "gate2", lock=lock)
            state = open_epoch(wiki_root, "gate2", "v1.gate2-fix", lock=lock)
        assert state.version == "v1.gate2-fix"
        assert state.wave_open is True

    def test_independent_branches_do_not_conflict(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            open_epoch(wiki_root, "gate1", "v1.gate1", lock=lock)
            # gate2 has no open wave yet, so this must NOT raise.
            open_epoch(wiki_root, "gate2", "v1.gate2", lock=lock)

    def test_duty_cycle_computation(self) -> None:
        state = BranchEpochState(version="v1", wave_open=True, nights_in_wave=3, nights_total=12)
        assert duty_cycle(state) == pytest.approx(0.25)

    def test_duty_cycle_zero_nights_is_zero(self) -> None:
        state = BranchEpochState(version="v1")
        assert duty_cycle(state) == 0.0

    def test_note_run_night_increments_counters(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            open_epoch(wiki_root, "gate2", "v1.gate2", lock=lock)
            note_run_night(wiki_root, lock=lock)
            report = note_run_night(wiki_root, lock=lock)
        assert report["gate2"] == pytest.approx(1.0)  # both nights inside the open wave


# ---------------------------------------------------------------------------
# Erasure-class refusal guard
# ---------------------------------------------------------------------------


class TestErasureClassGuard:
    def test_refuses_pii_flagged_page(self, tmp_path: Path) -> None:
        page = tmp_path / "person.md"
        page.write_text(
            "---\nname: Jane\ntype: person\npii: true\n---\nsome fact\n",
            encoding="utf-8",
        )
        reason = refuse_if_erasure_class(page)
        assert reason is not None
        assert "athenaeum#712" in reason

    def test_allows_ordinary_page(self, tmp_path: Path) -> None:
        page = tmp_path / "topic.md"
        _write_page(page, name="topic")
        assert refuse_if_erasure_class(page) is None

    def test_record_pair_decision_refuses_erasure_class_pair(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir(parents=True)
        pii_page = wiki_root / "jane.md"
        pii_page.write_text(
            "---\nname: Jane\ntype: person\npii: true\n---\nfact\n", encoding="utf-8"
        )
        ordinary = wiki_root / "topic.md"
        _write_page(ordinary, name="topic")

        lock = RunLock(tmp_path)
        with lock:
            result = record_pair_decision(
                wiki_root,
                source_a=str(pii_page),
                source_b=str(ordinary),
                verdict="duplicate",
                decided_by="pipeline:merge-approve",
                lock=lock,
            )
        assert result["ok"] is False
        assert result["error_code"] == "erasure_class_refused"
        assert ledger_count(wiki_root) == 0


# ---------------------------------------------------------------------------
# Off-corpus ledger-shard routing (issue athenaeum#984 AC3)
# ---------------------------------------------------------------------------


class TestOffCorpusLedgerRouting:
    """A pair with an erasure-class side must land on the off-corpus ledger
    shard, in the SAME purgeable store as the off-corpus index — never the
    in-git ledger above. This is deliberately the SAME fixture shape as
    ``TestErasureClassGuard.test_record_pair_decision_refuses_erasure_class_pair``
    (a cross-boundary pair: one erasure-class source, one ordinary corpus
    source) so the only variable between "refuse" and "route off-corpus" is
    whether *config*/*knowledge_root* are supplied — proving the off state
    is unchanged and the on state is additive, not a behavior swap."""

    @staticmethod
    def _off_corpus_config(off_corpus_dir: Path) -> dict:
        return {
            "off_corpus": {"enabled": True, "adapter": "off-corpus-test"},
            "storage": {
                "adapters": {
                    "off-corpus-test": {
                        "backing_store": "markdown",
                        "surface_root": str(off_corpus_dir),
                        "corpus_policy": {
                            "embedded": False,
                            "recallable": True,
                            "merge_eligible": False,
                        },
                    },
                },
            },
        }

    def test_cross_boundary_pair_routes_to_off_corpus_and_not_git(
        self, tmp_path: Path
    ) -> None:
        """AC3's adversarial test: EXACTLY ONE side of the pair is
        erasure-class (the other is an ordinary corpus page) — a
        cross-boundary pair, not a fully-off-corpus one — and it must still
        route off-git in its entirety, never split or partially hashed into
        the in-git ledger."""
        from athenaeum import off_corpus

        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        pii_page = wiki_root / "jane.md"
        pii_page.write_text(
            "---\nname: Jane\ntype: person\npii: true\n---\nfact\n", encoding="utf-8"
        )
        ordinary = wiki_root / "topic.md"
        _write_page(ordinary, name="topic")

        off_corpus_dir = tmp_path / "off-corpus-store"
        off_corpus_dir.mkdir()
        config = self._off_corpus_config(off_corpus_dir)

        lock = RunLock(knowledge_root)
        with lock:
            result = record_pair_decision(
                wiki_root,
                source_a=str(pii_page),
                source_b=str(ordinary),
                verdict="duplicate",
                decided_by="pipeline:merge-approve",
                lock=lock,
                config=config,
                knowledge_root=knowledge_root,
            )

        assert result["ok"] is True
        assert result["ledger"] == "off-corpus"

        # AC3's core assertion: the pair must NOT appear in git (the in-git
        # ledger stays empty).
        assert ledger_count(wiki_root) == 0

        # ...and MUST appear in the off-corpus ledger shard, physically
        # outside the git working tree (off_corpus_dir is a sibling of
        # knowledge_root, never a subdirectory of it).
        store = off_corpus.off_corpus_store(config, knowledge_root)
        assert store is not None
        assert knowledge_root not in off_corpus_dir.parents

        import json as _json

        ledger_dir = off_corpus_dir / off_corpus.LEDGER_DIRNAME
        assert ledger_dir.is_dir()
        partitions = list(ledger_dir.glob("*.jsonl"))
        assert len(partitions) == 1
        lines = [
            _json.loads(line)
            for line in partitions[0].read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(lines) == 1
        assert lines[0]["pair"] == result["pair"]

    def test_fully_off_corpus_pair_also_routes_off_git(self, tmp_path: Path) -> None:
        """Both sides erasure-class — the simpler, non-adversarial case,
        checked too so the adversarial cross-boundary test above is not the
        only coverage."""
        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        jane = wiki_root / "jane.md"
        jane.write_text(
            "---\nname: Jane\ntype: person\npii: true\n---\nfact one\n", encoding="utf-8"
        )
        jane2 = wiki_root / "jane2.md"
        jane2.write_text(
            "---\nname: Jane 2\ntype: person\npii: true\n---\nfact two\n", encoding="utf-8"
        )

        off_corpus_dir = tmp_path / "off-corpus-store"
        off_corpus_dir.mkdir()
        config = self._off_corpus_config(off_corpus_dir)

        lock = RunLock(knowledge_root)
        with lock:
            result = record_pair_decision(
                wiki_root,
                source_a=str(jane),
                source_b=str(jane2),
                verdict="duplicate",
                decided_by="pipeline:merge-approve",
                lock=lock,
                config=config,
                knowledge_root=knowledge_root,
            )
        assert result["ok"] is True
        assert result["ledger"] == "off-corpus"
        assert ledger_count(wiki_root) == 0

    def test_without_config_still_refuses_exactly_as_before(self, tmp_path: Path) -> None:
        """The pre-athenaeum#984 default: config/knowledge_root omitted ->
        refuse-and-drop, byte-identical to before this issue."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir(parents=True)
        pii_page = wiki_root / "jane.md"
        pii_page.write_text(
            "---\nname: Jane\ntype: person\npii: true\n---\nfact\n", encoding="utf-8"
        )
        ordinary = wiki_root / "topic.md"
        _write_page(ordinary, name="topic")

        lock = RunLock(tmp_path)
        with lock:
            result = record_pair_decision(
                wiki_root,
                source_a=str(pii_page),
                source_b=str(ordinary),
                verdict="duplicate",
                decided_by="pipeline:merge-approve",
                lock=lock,
            )
        assert result["ok"] is False
        assert result["error_code"] == "erasure_class_refused"
        assert ledger_count(wiki_root) == 0

    def test_misconfigured_off_corpus_falls_back_to_refuse(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """issue athenaeum#1280 finding A / athenaeum#984 follow-up: the defensive
        branch in ``record_pair_decision`` around
        ``off_corpus.off_corpus_adapter(config)`` — ``off_corpus.enabled`` is
        true but ``off_corpus.adapter`` names an adapter that does not exist
        in ``storage.adapters`` (:func:`athenaeum.off_corpus.off_corpus_adapter`
        raises :class:`~athenaeum.off_corpus.OffCorpusConfigError`) — shipped
        with zero test assertions. This synthesizes exactly that
        misconfiguration (a fixture for a condition that cannot occur except
        through operator config error, per the issue's "cannot be reached in
        normal operation is exactly the case a fixture exists for") and
        asserts the fallback is the SAME safe refusal as the no-config
        default: never a crash, never a silent write to either ledger.
        """
        import logging

        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        pii_page = wiki_root / "jane.md"
        pii_page.write_text(
            "---\nname: Jane\ntype: person\npii: true\n---\nfact\n", encoding="utf-8"
        )
        ordinary = wiki_root / "topic.md"
        _write_page(ordinary, name="topic")

        # off_corpus.enabled=True, but off_corpus.adapter names a
        # storage.adapters entry that does not exist -> off_corpus_adapter()
        # raises OffCorpusConfigError (never a silent fallback, per its own
        # docstring's D6 reference) rather than resolving a real adapter.
        config = {
            "off_corpus": {"enabled": True, "adapter": "does-not-exist"},
            "storage": {"adapters": {}},
        }

        lock = RunLock(knowledge_root)
        with caplog.at_level(logging.WARNING, logger="athenaeum.verdicts"):
            with lock:
                result = record_pair_decision(
                    wiki_root,
                    source_a=str(pii_page),
                    source_b=str(ordinary),
                    verdict="duplicate",
                    decided_by="pipeline:merge-approve",
                    lock=lock,
                    config=config,
                    knowledge_root=knowledge_root,
                )

        # Same observable refusal as the disabled/omitted-config path...
        assert result["ok"] is False
        assert result["error_code"] == "erasure_class_refused"
        assert "ledger" not in result
        assert ledger_count(wiki_root) == 0
        # ...but reached via the misconfiguration branch specifically, not
        # merely "off_corpus disabled" — pin the branch, not just the
        # outcome, so a future change that silently skips logging (or
        # silently treats misconfiguration as "disabled") is caught.
        assert any(
            "misconfigured" in rec.message for rec in caplog.records
        ), [rec.message for rec in caplog.records]


# ---------------------------------------------------------------------------
# ensure_ledger_initialized — the "flag on" run-finalize contract
# ---------------------------------------------------------------------------


class TestEnsureLedgerInitialized:
    def test_creates_well_formed_empty_ledger(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            d = ensure_ledger_initialized(wiki_root, lock=lock)
        assert d.is_dir()
        assert (d / "_verdicts_epochs.json").exists()
        assert ledger_count(wiki_root) == 0  # well-formed, comparator-empty

    def test_idempotent(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            ensure_ledger_initialized(wiki_root, lock=lock)
            epath = wiki_root / "_verdicts" / "_verdicts_epochs.json"
            before = epath.read_text(encoding="utf-8")
            ensure_ledger_initialized(wiki_root, lock=lock)
            after = epath.read_text(encoding="utf-8")
        assert before == after


# ---------------------------------------------------------------------------
# Conflict injection: a writer lands between our read and our put (athenaeum#3245)
# ---------------------------------------------------------------------------


def _race_first_put(monkeypatch: pytest.MonkeyPatch, interfere) -> dict:
    """Run *interfere()* just before the first ``files.put``; the put then conflicts."""
    from athenaeum.storage import wiki_dir

    real_put = wiki_dir._Files.put
    calls = {"n": 0}

    def racing_put(self, name, data, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            interfere()
        return real_put(self, name, data, **kwargs)

    monkeypatch.setattr(wiki_dir._Files, "put", racing_put)
    return calls


class TestConflictInjection:
    def test_mark_pairs_stale_re_plans_and_counts_what_it_wrote(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            part = append_verdict(wiki_root, _entry("a1", "a2"), lock=lock)
            first = _entry("a1", "a2")

            def interfere() -> None:
                with open(part, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(_entry("c1", "c2").to_dict(), separators=(",", ":")) + "\n")

            calls = _race_first_put(monkeypatch, interfere)
            marked = mark_pairs_stale(wiki_root, {first.pair: "page changed"}, lock=lock)
        assert marked == 1
        assert calls["n"] == 2
        assert lookup_pair(wiki_root, first.pair).stale is True
        assert lookup_pair(wiki_root, _entry("c1", "c2").pair) is not None  # the racer survives

    def test_compact_re_plans_without_duplicating_history(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            old = append_verdict(wiki_root, _entry(at="2026-07-01"), lock=lock)
            append_verdict(wiki_root, _entry(at="2026-08-01", verdict="contradiction"), lock=lock)

            def interfere() -> None:
                with open(old, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(_entry("c1", "c2").to_dict(), separators=(",", ":")) + "\n")

            calls = _race_first_put(monkeypatch, interfere)
            result = compact(wiki_root, lock=lock)
        assert calls["n"] >= 2
        assert result.moved_to_history == 1
        history = (wiki_root / "_verdicts" / "_verdicts_history.jsonl").read_text()
        assert len(history.splitlines()) == 1
        assert lookup_pair(wiki_root, _entry("c1", "c2").pair) is not None

    def test_epoch_registry_edit_re_plans_against_the_newer_registry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wiki_root = tmp_path / "wiki"
        lock = RunLock(tmp_path)
        with lock:
            ensure_ledger_initialized(wiki_root, lock=lock)
            from athenaeum.verdicts import load_epoch_registry, save_epoch_registry

            def interfere() -> None:
                registry = load_epoch_registry(wiki_root)
                registry["other"] = BranchEpochState(version="v9", wave_open=False)
                save_epoch_registry(wiki_root, registry, lock=lock)

            calls = _race_first_put(monkeypatch, interfere)
            open_epoch(wiki_root, "main", "v1", lock=lock)
            registry = load_epoch_registry(wiki_root)
        assert calls["n"] >= 2
        assert set(registry) == {"main", "other"}


def test_compact_gives_up_after_the_last_attempt_and_the_next_run_does_not_duplicate_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from athenaeum.storage import ConflictError, wiki_dir

    wiki_root = tmp_path / "wiki"
    lock = RunLock(tmp_path)
    with lock:
        old = append_verdict(wiki_root, _entry(at="2026-07-01"), lock=lock)
        append_verdict(wiki_root, _entry(at="2026-08-01", verdict="contradiction"), lock=lock)
        real_put = wiki_dir._Files.put

        def always_racing(self, name, data, **kwargs):
            with open(old, "a", encoding="utf-8") as fh:  # a writer lands before every put
                fh.write(json.dumps(_entry("c1", "c2").to_dict(), separators=(",", ":")) + "\n")
            return real_put(self, name, data, **kwargs)

        monkeypatch.setattr(wiki_dir._Files, "put", always_racing)
        with pytest.raises(ConflictError):
            compact(wiki_root, lock=lock)
        monkeypatch.setattr(wiki_dir._Files, "put", real_put)
        compact(wiki_root, lock=lock)
    history = (wiki_root / "_verdicts" / "_verdicts_history.jsonl").read_text().splitlines()
    assert len(history) == len(set(history))  # no line twice
    assert sum('"pair":"alpha+beta"' in line for line in history) == 1
