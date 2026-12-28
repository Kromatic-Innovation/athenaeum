# SPDX-License-Identifier: Apache-2.0
"""Pending-batch handle store and raw-file lease (issue athenaeum#1143).

The hazard this store exists to close: :func:`athenaeum.intake.discover_raw_files`
has no in-flight or claim concept, and raw files are only unlinked on finalize
success — so under a submit-and-exit design, run N submits 300 files and exits,
and run N+1 rediscovers the same 300 and resubmits them at full price. Silently.

These tests are organised by the issue's acceptance criteria, and each class
names the one it covers.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import batch_state, librarian, run_settings, storage
from athenaeum.intake import discover_raw_files
from athenaeum.models import RawFile
from athenaeum.request_context import RequestContext
from athenaeum.storage import local


@pytest.fixture
def open_over() -> Any:
    """Opens (once per root) a files-backed store over a directory (athenaeum#3919).

    Opened inside ``acting_as(RequestContext.system("cli"))``, as the ``store`` fixture is;
    the stores close and the caller is left when the test ends.
    """
    opened: dict[str, Any] = {}
    with contextlib.ExitStack() as stack:
        stack.enter_context(storage.acting_as(RequestContext.system("cli")))

        def _open(root: Path) -> Any:
            key = str(Path(root).resolve())
            if key not in opened:
                facade = storage.open_facade({"storage": {"history": "none"}}, root, create=True)
                close = getattr(facade, "close", None)
                if callable(close):
                    stack.callback(close)
                opened[key] = facade
            return opened[key]

        yield _open

NOW = datetime(2026, 8, 26, 12, 0, 0, tzinfo=timezone.utc)


def _raw(tmp_path: Path, source: str, name: str, body: str = "hello", *, content_reader) -> RawFile:
    """A RawFile on disk under ``<tmp_path>/raw/<source>/<name>``."""
    path = tmp_path / "raw" / source / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    stem = name.removesuffix(".md")
    timestamp, _, uuid8 = stem.rpartition("-")
    return RawFile(
        path=path, source=source, timestamp=timestamp, uuid8=uuid8, reader=content_reader
    )


def _record(cache_dir: Path, raws: dict[str, RawFile], **kw: object) -> object:
    kw.setdefault("batch_id", "msgbatch_1")
    kw.setdefault("knob", "classify")
    kw.setdefault("now", NOW)
    return batch_state.record_handle(cache_dir, refs=raws, **kw)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# AC1 — the module, its surface, its store, and its layering
# ---------------------------------------------------------------------------


class TestModuleContract:
    def test_public_surface(self) -> None:
        for name in (
            "load",
            "record_handle",
            "retire_handle",
            "leased_refs",
        ):
            assert callable(getattr(batch_state, name)), name

    def test_store_lives_at_pending_batches_json(self, tmp_path: Path, content_reader) -> None:
        assert batch_state.store_path(tmp_path) == tmp_path / "pending_batches.json"
        _record(
            tmp_path,
            {
                "cid-1": _raw(
                    tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
                )
            },
        )
        assert (tmp_path / "pending_batches.json").exists()

    def test_writes_go_through_the_local_state_face(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """A torn store is a store that fails open into a double-submit."""
        calls: list[Path] = []
        real = local.State.put

        def spy(self: local.State, value: object, **kw: object) -> str:
            calls.append(self._path)
            return real(self, value, **kw)  # type: ignore[arg-type]

        monkeypatch.setattr(local.State, "put", spy)
        _record(
            tmp_path,
            {
                "cid-1": _raw(
                    tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
                )
            },
        )
        assert calls == [tmp_path / "pending_batches.json"]

    def test_resolve_cache_dir_honors_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path))
        assert batch_state.resolve_cache_dir() == tmp_path

    def test_docstring_cites_the_precedent_and_states_the_layering(self) -> None:
        doc = batch_state.__doc__ or ""
        assert "detection_state" in doc
        assert "L3 service" in doc
        assert "never imports" in doc and "librarian" in doc

    def test_never_imports_librarian(self) -> None:
        """Layering is enforced, not merely documented."""
        source = Path(batch_state.__file__).read_text(encoding="utf-8")
        imported: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
                if node.module == "athenaeum":
                    imported.update(f"athenaeum.{a.name}" for a in node.names)
        assert "athenaeum.librarian" not in imported
        assert {"athenaeum.config_core", "athenaeum.run_settings", "athenaeum.storage"} <= imported


# ---------------------------------------------------------------------------
# AC2 — fail-open: a marker store must never break the run it guards
# ---------------------------------------------------------------------------


class TestFailOpen:
    def test_missing_store_loads_empty(self, tmp_path: Path) -> None:
        assert batch_state.load(tmp_path) == {}

    def test_empty_file_loads_empty_and_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        batch_state.store_path(tmp_path).write_text("", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="athenaeum.batch_state"):
            assert batch_state.load(tmp_path) == {}
        assert "pending-batch store" in caplog.text

    def test_corrupt_store_loads_empty_and_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        batch_state.store_path(tmp_path).write_text("{not json", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="athenaeum.batch_state"):
            assert batch_state.load(tmp_path) == {}
        assert "unreadable" in caplog.text

    def test_non_object_json_loads_empty(self, tmp_path: Path) -> None:
        batch_state.store_path(tmp_path).write_text("[1,2,3]", encoding="utf-8")
        assert batch_state.load(tmp_path) == {}

    def test_unknown_version_loads_empty(self, tmp_path: Path) -> None:
        batch_state.store_path(tmp_path).write_text(
            json.dumps({"version": 99, "handles": {"b": {}}}), encoding="utf-8"
        )
        assert batch_state.load(tmp_path) == {}

    def test_malformed_handle_entries_are_dropped_not_raised(self, tmp_path: Path) -> None:
        batch_state.store_path(tmp_path).write_text(
            json.dumps(
                {
                    "version": batch_state.STORE_VERSION,
                    "handles": {
                        "good": {"knob": "classify", "refs": {"c1": {"ref": "s/a.md"}}},
                        "bad": ["not", "a", "dict"],
                        "": {"knob": "write"},
                    },
                }
            ),
            encoding="utf-8",
        )
        loaded = batch_state.load(tmp_path)
        assert set(loaded) == {"good"}
        assert loaded["good"].refs["c1"].ref == "s/a.md"

    def test_unparseable_lease_stamp_does_not_strand_intake(self, tmp_path: Path) -> None:
        """A corrupt stamp reads as NO lease, never an infinite one."""
        batch_state.store_path(tmp_path).write_text(
            json.dumps(
                {
                    "version": batch_state.STORE_VERSION,
                    "handles": {
                        "b": {
                            "knob": "classify",
                            "leased_until": "not-a-timestamp",
                            "refs": {"c1": {"ref": "s/a.md"}},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        assert batch_state.leased_refs(tmp_path, now=NOW) == set()

    def test_unwritable_store_warns_and_does_not_raise(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        content_reader,
    ) -> None:
        def boom(*_a: object, **_k: object) -> None:
            raise OSError("read-only filesystem")

        monkeypatch.setattr(local.State, "put", boom)
        with caplog.at_level(logging.WARNING, logger="athenaeum.batch_state"):
            _record(
                tmp_path,
                {
                    "c1": _raw(
                        tmp_path,
                        "s",
                        "2026-01-01T00-00-00-aaaaaaaa.md",
                        content_reader=content_reader,
                    )
                },
            )
        assert "write failed" in caplog.text

    def test_a_corrupt_store_does_not_break_the_claim_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """The end-to-end fail-open assertion the AC asks for."""
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        batch_state.store_path(cache_dir).write_text("{{{ truncated", encoding="utf-8")
        raw = _raw(tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader)
        ctx = SimpleNamespace(raw_files=[raw], dry_run=False)
        librarian._apply_pending_batch_leases(ctx)  # type: ignore[arg-type]
        assert ctx.raw_files == [raw]


# ---------------------------------------------------------------------------
# AC3 — per custom_id: ref, absolute path, content hash taken at CLAIM time
# ---------------------------------------------------------------------------


class TestHandleContents:
    def test_records_ref_absolute_path_and_hash_per_custom_id(
        self, tmp_path: Path, content_reader
    ) -> None:
        a = _raw(
            tmp_path,
            "src-a",
            "2026-01-01T00-00-00-aaaaaaaa.md",
            body="alpha",
            content_reader=content_reader,
        )
        b = _raw(
            tmp_path,
            "src-b",
            "2026-01-02T00-00-00-bbbbbbbb.md",
            body="beta",
            content_reader=content_reader,
        )
        _record(tmp_path, {"cid-a": a, "cid-b": b})
        handle = batch_state.load(tmp_path)["msgbatch_1"]
        assert set(handle.refs) == {"cid-a", "cid-b"}
        assert handle.refs["cid-a"].ref == a.ref
        assert Path(handle.refs["cid-a"].path).is_absolute()
        assert Path(handle.refs["cid-a"].path) == a.path.resolve()
        assert handle.refs["cid-a"].content_hash == batch_state.content_hash(a.path)
        assert handle.refs["cid-a"].content_hash != handle.refs["cid-b"].content_hash

    def test_hash_is_the_documented_algorithm_not_merely_content_dependent(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Pinned to an INDEPENDENTLY computed expectation.

        Deriving the expected value from :func:`batch_state.content_hash`
        itself would let any content-dependent-but-wrong algorithm pass; the
        collect phase compares these hashes across runs, so the algorithm is
        part of the contract, not an implementation detail.
        """
        expected = hashlib.sha256(b"alpha").hexdigest()[:16]
        raw = _raw(
            tmp_path,
            "s",
            "2026-01-01T00-00-00-aaaaaaaa.md",
            body="alpha",
            content_reader=content_reader,
        )
        assert batch_state.content_hash(raw.path) == expected
        _record(tmp_path, {"cid-a": raw})
        assert batch_state.load(tmp_path)["msgbatch_1"].refs["cid-a"].content_hash == expected

    def test_falsy_path_is_rejected_rather_than_resolved_to_cwd(self, tmp_path: Path) -> None:
        """``Path("")`` resolves to the CWD — that must never become a lease."""
        _record(tmp_path, {"cid-a": SimpleNamespace(ref="s/a.md", path="")})
        assert batch_state.load(tmp_path)["msgbatch_1"].refs == {}

    def test_hash_is_taken_at_claim_time_not_read_time(
        self, tmp_path: Path, content_reader
    ) -> None:
        raw = _raw(
            tmp_path,
            "s",
            "2026-01-01T00-00-00-aaaaaaaa.md",
            body="original",
            content_reader=content_reader,
        )
        claimed = batch_state.content_hash(raw.path)
        _record(tmp_path, {"cid-a": raw})
        raw.path.write_text("rewritten under the batch", encoding="utf-8")
        stored = batch_state.load(tmp_path)["msgbatch_1"].refs["cid-a"].content_hash
        assert stored == claimed != batch_state.content_hash(raw.path)

    def test_records_batch_id_knob_submitted_at_and_phase(
        self, tmp_path: Path, content_reader
    ) -> None:
        _record(
            tmp_path,
            {
                "cid-a": _raw(
                    tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
                )
            },
            batch_id="msgbatch_write",
            knob="write",
        )
        handle = batch_state.load(tmp_path)["msgbatch_write"]
        assert handle.batch_id == "msgbatch_write"
        assert handle.knob == "write"
        assert handle.submitted_at == "2026-08-26T12:00:00Z"
        assert handle.phase == batch_state.DEFAULT_PHASE == "submitted"

    def test_unreadable_raw_file_hashes_empty_rather_than_raising(
        self, tmp_path: Path, content_reader
    ) -> None:
        missing = RawFile(
            path=tmp_path / "gone.md",
            source="s",
            timestamp="2026-01-01",
            uuid8="aaaaaaaa",
            reader=content_reader,
        )
        _record(tmp_path, {"cid-a": missing})
        assert batch_state.load(tmp_path)["msgbatch_1"].refs["cid-a"].content_hash == ""

    def test_empty_batch_id_records_nothing(self, tmp_path: Path) -> None:
        assert _record(tmp_path, {}, batch_id="") is None
        assert batch_state.load(tmp_path) == {}

    def test_re_recording_replaces_and_re_leases(self, tmp_path: Path, content_reader) -> None:
        raw = _raw(tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader)
        _record(tmp_path, {"cid-a": raw})
        first = batch_state.load(tmp_path)["msgbatch_1"].leased_until
        _record(tmp_path, {"cid-a": raw}, now=NOW + timedelta(hours=1))
        second = batch_state.load(tmp_path)["msgbatch_1"].leased_until
        assert second is not None and first is not None and second > first
        assert len(batch_state.load(tmp_path)) == 1


# ---------------------------------------------------------------------------
# AC4 — leased_until, the 72h default, and the <= 0 opt-out
# ---------------------------------------------------------------------------


class TestLeaseResolution:
    def test_default_is_72h(self) -> None:
        assert run_settings.DEFAULT_BATCH_LEASE_SECONDS == 259200.0 == 72 * 3600
        assert run_settings.resolve_batch_lease_seconds(None) == 259200.0

    def test_leased_until_is_now_plus_the_resolved_lease(
        self, tmp_path: Path, content_reader
    ) -> None:
        _record(
            tmp_path,
            {
                "cid-a": _raw(
                    tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
                )
            },
        )
        assert batch_state.load(tmp_path)["msgbatch_1"].leased_until == "2026-08-29T12:00:00Z"

    def test_yaml_overrides_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_BATCH_LEASE_SECONDS", raising=False)
        cfg = {"librarian": {"batch_lease_seconds": 60}}
        assert run_settings.resolve_batch_lease_seconds(cfg) == 60.0

    def test_env_wins_over_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_BATCH_LEASE_SECONDS", "120")
        assert (
            run_settings.resolve_batch_lease_seconds({"librarian": {"batch_lease_seconds": 60}})
            == 120.0
        )

    @pytest.mark.parametrize("bad", [True, "not-a-number", None])
    def test_bool_and_non_numeric_fall_through_to_default(
        self, bad: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_BATCH_LEASE_SECONDS", raising=False)
        assert (
            run_settings.resolve_batch_lease_seconds({"librarian": {"batch_lease_seconds": bad}})
            == run_settings.DEFAULT_BATCH_LEASE_SECONDS
        )

    @pytest.mark.parametrize("value", [0, -1])
    def test_non_positive_disables_leasing(
        self, value: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_BATCH_LEASE_SECONDS", raising=False)
        cfg = {"librarian": {"batch_lease_seconds": value}}
        assert run_settings.resolve_batch_lease_seconds(cfg) is None

    def test_record_handle_honors_a_yaml_lease_length_passed_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """The shape a real submit-side caller uses: ``config=ctx.config``.

        Testing the resolver in isolation leaves the plumbing INSIDE
        ``record_handle`` untested — a passthrough that silently ignored its
        ``config`` would still pass every other test in this class.
        """
        monkeypatch.delenv("ATHENAEUM_BATCH_LEASE_SECONDS", raising=False)
        _record(
            tmp_path,
            {
                "cid-a": _raw(
                    tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
                )
            },
            config={"librarian": {"batch_lease_seconds": 3600}},
        )
        assert batch_state.load(tmp_path)["msgbatch_1"].leased_until == "2026-08-26T13:00:00Z"

    def test_record_handle_config_none_falls_back_to_the_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_BATCH_LEASE_SECONDS", raising=False)
        _record(
            tmp_path,
            {
                "cid-a": _raw(
                    tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
                )
            },
        )
        assert batch_state.load(tmp_path)["msgbatch_1"].leased_until == "2026-08-29T12:00:00Z"

    def test_disabled_leasing_records_a_handle_with_no_lease(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """The explicit opt-out: the handle is still recorded, nothing is held."""
        monkeypatch.setenv("ATHENAEUM_BATCH_LEASE_SECONDS", "0")
        raw = _raw(tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader)
        _record(tmp_path, {"cid-a": raw})
        handle = batch_state.load(tmp_path)["msgbatch_1"]
        assert handle.leased_until is None
        assert handle.refs["cid-a"].ref == raw.ref
        assert batch_state.leased_refs(tmp_path, now=NOW) == set()


# ---------------------------------------------------------------------------
# AC5 — the claim loop excludes leased refs; discover_raw_files is UNCHANGED
# ---------------------------------------------------------------------------


class TestClaimLoopFiltering:
    def test_leased_refs_reports_live_leases_only(self, tmp_path: Path, content_reader) -> None:
        a = _raw(tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader)
        b = _raw(tmp_path, "s", "2026-01-02T00-00-00-bbbbbbbb.md", content_reader=content_reader)
        _record(tmp_path, {"c1": a, "c2": b})
        assert batch_state.leased_refs(tmp_path, now=NOW + timedelta(hours=1)) == {a.ref, b.ref}
        assert batch_state.leased_refs(tmp_path, now=NOW + timedelta(days=4)) == set()

    def test_lease_expires_at_leased_until_not_one_tick_after(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Pins the tie-break so a future ``>`` -> ``>=`` edit cannot flip it."""
        raw = _raw(tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader)
        _record(tmp_path, {"c1": raw})
        expiry = NOW + timedelta(seconds=run_settings.DEFAULT_BATCH_LEASE_SECONDS)
        assert batch_state.leased_refs(tmp_path, now=expiry - timedelta(seconds=1)) == {raw.ref}
        assert batch_state.leased_refs(tmp_path, now=expiry) == set()

    @pytest.mark.skipif(not hasattr(time, "tzset"), reason="POSIX tzset only")
    def test_a_naive_now_is_read_as_utc_not_local(self, tmp_path: Path, content_reader) -> None:
        """A naive ``now`` must not be reinterpreted as LOCAL time.

        Run under a deliberately non-UTC local zone (UTC+14). Under a plain
        ``astimezone()`` the naive stamp would be read as +14 and the lease
        would land 14h early; asserting this on a UTC-local machine — which
        every container here happens to be — would prove nothing at all.

        ``tzset()`` mutates PROCESS-GLOBAL C-level state that ``monkeypatch``
        cannot restore on its own, and the suite runs under ``pytest-randomly``
        — so the restore is an explicit ``finally``, not a fixture teardown
        whose ordering would decide whether the rest of the run sees UTC+14.
        """
        original_tz = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "Pacific/Kiritimati"  # UTC+14, no DST
            time.tzset()
            raw = _raw(
                tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
            )
            _record(tmp_path, {"c1": raw}, now=NOW.replace(tzinfo=None))
            handle = batch_state.load(tmp_path)["msgbatch_1"]
            assert handle.leased_until == "2026-08-29T12:00:00Z"
            naive_mid_lease = (NOW + timedelta(hours=1)).replace(tzinfo=None)
            assert batch_state.leased_refs(tmp_path, now=naive_mid_lease) == {raw.ref}
        finally:
            if original_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = original_tz
            time.tzset()

    def test_claim_pass_drops_leased_files_and_keeps_the_rest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """Regression guard for athenaeum#1190: this test previously called
        :func:`~athenaeum.librarian._apply_pending_batch_leases`, which reaches
        :func:`~athenaeum.batch_state.leased_refs` with NO explicit ``now`` —
        so it read the REAL wall clock while the lease was recorded against
        the fixed ``NOW`` fixture. That is a time bomb, not a lease-filter
        bug: once real time passed ``NOW + DEFAULT_BATCH_LEASE_SECONDS``
        (2026-08-29T12:00:00Z), the lease read as already-expired and
        ``leased_refs`` legitimately returned an empty set, so the claim loop
        had nothing to filter — both files "survived" for a reason that had
        nothing to do with the filtering logic under test. Freezing
        ``batch_state._now`` to the same fixed instant used to record the
        lease makes this test exercise the filter itself, indefinitely.
        """
        cache_dir = tmp_path / "cache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        monkeypatch.setattr(batch_state, "_now", lambda: NOW)
        leased = _raw(
            tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
        )
        free = _raw(tmp_path, "s", "2026-01-02T00-00-00-bbbbbbbb.md", content_reader=content_reader)
        _record(cache_dir, {"c1": leased})
        ctx = SimpleNamespace(raw_files=[leased, free], dry_run=False)
        librarian._apply_pending_batch_leases(ctx)  # type: ignore[arg-type]
        assert [r.ref for r in ctx.raw_files] == [free.ref]

    def test_discover_raw_files_still_returns_leased_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader, store: Any
    ) -> None:
        """Discovery stays pure filesystem enumeration — the filter is the
        claim loop's job, never ``discover_raw_files``'s."""
        # Beside the store's root, not inside it (a machine-local kind may not share a
        # directory with store content).
        cache_dir = tmp_path.with_name(tmp_path.name + "-cache")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        leased = _raw(
            tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
        )
        _record(cache_dir, {"c1": leased})
        discovered = discover_raw_files(store, reader=content_reader)
        assert [r.ref for r in discovered] == [leased.ref]

    def test_claim_loop_is_wired_immediately_after_discovery(self) -> None:
        """Structural guard: the filter cannot be silently unhooked.

        Scoped to the CLAIM site (the one that assigns ``ctx.raw_files``) —
        the drain advisor's separate ``discover_raw_files`` call is a backlog
        COUNT of what is on disk, not a claim, and is deliberately untouched.
        """
        source = Path(librarian.__file__).read_text(encoding="utf-8").splitlines()
        sites = [
            i
            for i, line in enumerate(source)
            if "ctx.raw_files = discover_raw_files(" in line
        ]
        assert sites, "entity-phase claim call not found"
        for i in sites:
            window = "\n".join(source[i : i + 5])
            assert "_apply_pending_batch_leases(ctx)" in window


# ---------------------------------------------------------------------------
# AC6 — an expired lease is released on the next claim pass
# ---------------------------------------------------------------------------


class TestExpiredLeaseRelease:
    def test_release_expired_leases_clears_only_the_expired(
        self, tmp_path: Path, content_reader
    ) -> None:
        old = _raw(tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader)
        new = _raw(tmp_path, "s", "2026-01-02T00-00-00-bbbbbbbb.md", content_reader=content_reader)
        _record(tmp_path, {"c1": old}, batch_id="old", now=NOW - timedelta(days=4))
        _record(tmp_path, {"c2": new}, batch_id="new", now=NOW)
        assert batch_state.release_expired_leases(tmp_path, now=NOW) == ["old"]
        handles = batch_state.load(tmp_path)
        assert handles["old"].leased_until is None
        assert handles["new"].leased_until is not None

    def test_expired_handle_is_kept_so_it_can_still_be_collected(
        self, tmp_path: Path, content_reader
    ) -> None:
        raw = _raw(tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader)
        _record(tmp_path, {"c1": raw}, now=NOW - timedelta(days=4))
        batch_state.release_expired_leases(tmp_path, now=NOW)
        handle = batch_state.load(tmp_path)["msgbatch_1"]
        assert handle.refs["c1"].ref == raw.ref
        assert handle.batch_id == "msgbatch_1"

    def test_nothing_expired_writes_nothing(self, tmp_path: Path, content_reader) -> None:
        _record(
            tmp_path,
            {
                "c1": _raw(
                    tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
                )
            },
        )
        before = batch_state.store_path(tmp_path).read_bytes()
        assert batch_state.release_expired_leases(tmp_path, now=NOW) == []
        assert batch_state.store_path(tmp_path).read_bytes() == before

    def test_next_claim_pass_releases_and_the_refs_become_claimable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """The AC end to end: an abandoned batch cannot strand its intake."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        raw = _raw(tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader)
        _record(cache_dir, {"c1": raw}, now=NOW - timedelta(days=4))
        ctx = SimpleNamespace(raw_files=[raw], dry_run=False)
        librarian._apply_pending_batch_leases(ctx)  # type: ignore[arg-type]
        assert [r.ref for r in ctx.raw_files] == [raw.ref]
        assert batch_state.load(cache_dir)["msgbatch_1"].leased_until is None


# ---------------------------------------------------------------------------
# AC7 — every clean non-dry-run exit path leaves no stale residue
# ---------------------------------------------------------------------------


class TestCleanExitPaths:
    #: The clean non-dry-run exits ``_clear_stale_deferred_manifest``'s own
    #: docstring enumerates, which the lease sweep must be paired with.
    ENUMERATED_EXITS = 4

    def test_every_manifest_clear_site_also_sweeps_leases(self) -> None:
        source = Path(librarian.__file__).read_text(encoding="utf-8").splitlines()
        sites = [
            i
            for i, line in enumerate(source)
            if "_clear_stale_deferred_manifest(" in line and not line.lstrip().startswith("def ")
        ]
        assert len(sites) >= self.ENUMERATED_EXITS, sites
        unpaired = [
            i + 1 for i in sites if "_sweep_pending_batch_leases()" not in source[i + 1]
        ]
        assert not unpaired, f"clean exit path(s) at line(s) {unpaired} do not sweep leases"

    def test_sweep_releases_expired_and_persists_live(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        cache_dir = tmp_path / "cache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        _record(
            cache_dir,
            {
                "c1": _raw(
                    tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
                )
            },
            batch_id="stale",
            now=datetime.now(timezone.utc) - timedelta(days=4),
        )
        _record(
            cache_dir,
            {
                "c2": _raw(
                    tmp_path, "s", "2026-01-02T00-00-00-bbbbbbbb.md", content_reader=content_reader
                )
            },
            batch_id="live",
            now=datetime.now(timezone.utc),
        )
        librarian._sweep_pending_batch_leases()
        handles = batch_state.load(cache_dir)
        assert handles["stale"].leased_until is None
        assert handles["live"].leased_until is not None

    def test_sweep_on_an_untouched_machine_is_a_no_op(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache_dir = tmp_path / "cache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        librarian._sweep_pending_batch_leases()
        assert not batch_state.store_path(cache_dir).exists()

    def test_retiring_the_last_handle_removes_the_store(
        self, tmp_path: Path, content_reader
    ) -> None:
        """No stale residue: a fully-collected machine keeps no sidecar."""
        _record(
            tmp_path,
            {
                "c1": _raw(
                    tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
                )
            },
        )
        batch_state.retire_handle(tmp_path, "msgbatch_1")
        assert batch_state.load(tmp_path) == {}
        assert not batch_state.store_path(tmp_path).exists()

    def test_retire_is_a_no_op_for_an_unknown_batch(self, tmp_path: Path, content_reader) -> None:
        _record(
            tmp_path,
            {
                "c1": _raw(
                    tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
                )
            },
        )
        batch_state.retire_handle(tmp_path, "never-recorded")
        batch_state.retire_handle(tmp_path, "")
        assert set(batch_state.load(tmp_path)) == {"msgbatch_1"}


# ---------------------------------------------------------------------------
# AC8 — --dry-run never writes a handle or takes a lease
# ---------------------------------------------------------------------------


class TestDryRun:
    def test_dry_run_claim_pass_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        cache_dir = tmp_path / "cache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        raw = _raw(tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader)
        _record(cache_dir, {"c1": raw}, now=datetime.now(timezone.utc) - timedelta(days=4))
        before = batch_state.store_path(cache_dir).read_bytes()
        ctx = SimpleNamespace(raw_files=[raw], dry_run=True)
        librarian._apply_pending_batch_leases(ctx)  # type: ignore[arg-type]
        assert batch_state.store_path(cache_dir).read_bytes() == before

    def test_dry_run_on_a_clean_machine_creates_no_store(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        cache_dir = tmp_path / "cache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        raw = _raw(tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader)
        ctx = SimpleNamespace(raw_files=[raw], dry_run=True)
        librarian._apply_pending_batch_leases(ctx)  # type: ignore[arg-type]
        assert not batch_state.store_path(cache_dir).exists()

    def test_dry_run_still_sees_the_same_claimable_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """Not writing must not mean not filtering — a dry run reports what a
        real run would claim."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        leased = _raw(
            tmp_path, "s", "2026-01-01T00-00-00-aaaaaaaa.md", content_reader=content_reader
        )
        free = _raw(tmp_path, "s", "2026-01-02T00-00-00-bbbbbbbb.md", content_reader=content_reader)
        expired = _raw(
            tmp_path, "s", "2026-01-03T00-00-00-cccccccc.md", content_reader=content_reader
        )
        _record(cache_dir, {"c1": leased}, batch_id="live", now=datetime.now(timezone.utc))
        _record(
            cache_dir,
            {"c2": expired},
            batch_id="stale",
            now=datetime.now(timezone.utc) - timedelta(days=4),
        )
        dry = SimpleNamespace(raw_files=[leased, free, expired], dry_run=True)
        librarian._apply_pending_batch_leases(dry)  # type: ignore[arg-type]
        wet = SimpleNamespace(raw_files=[leased, free, expired], dry_run=False)
        librarian._apply_pending_batch_leases(wet)  # type: ignore[arg-type]
        assert [r.ref for r in dry.raw_files] == [r.ref for r in wet.raw_files]
        assert [r.ref for r in dry.raw_files] == [free.ref, expired.ref]


# ---------------------------------------------------------------------------
# Issue athenaeum#2469 — reconcile_ledger_path's one-time migration off
# wiki_root. The resolver used to prefer wiki_root by default and gate its
# legacy-cache-dir fallback on a bare `exists()` (the athenaeum#1512 defect);
# it now always resolves to the cache dir and actively migrates a populated
# legacy file into it via StorageFacade.migrate_legacy_ledger, gated by
# legacy_ledger._has_migrated_content instead.
# ---------------------------------------------------------------------------


class TestRecordReconciliationFailsOpen:
    def test_an_argument_that_is_not_a_store_loses_the_record_not_the_run(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """athenaeum#3919: a path is no longer converted, so ``store.directory`` raises
        ``AttributeError``; the ledger write still fails open with a warning."""
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        not_a_store: Any = tmp_path / "kr"

        with caplog.at_level(logging.WARNING, logger="athenaeum.batch_state"):
            written = batch_state.record_reconciliation(
                not_a_store,
                batch_id="b-1",
                knob="k",
                reason="unretrievable",
                refs=["raw/a.md"],
                submitted_at="2026-01-01T00:00:00Z",
                cache_dir=cache_dir,
            )

        assert written is False
        assert "the record is lost" in caplog.text
        assert not (cache_dir / batch_state.RECONCILE_LEDGER_FILENAME).exists()


class TestReconcileLedgerPathMigration:
    @staticmethod
    def _roots(tmp_path: Path) -> tuple[Path, Path]:
        # The store opens over ``wiki_root.parent``; the cache dir stays outside it (a
        # machine-local kind may not share a directory with store content).
        wiki_root = tmp_path / "kr" / "wiki"
        wiki_root.mkdir(parents=True)
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        return wiki_root, cache_dir

    def test_a_fresh_install_writes_only_to_the_cache_dir(
        self, tmp_path: Path, open_over: Any
    ) -> None:
        wiki_root, cache_dir = self._roots(tmp_path)

        resolved = batch_state.reconcile_ledger_path(
            open_over(wiki_root.parent), cache_dir=cache_dir
        )

        assert resolved == cache_dir / batch_state.RECONCILE_LEDGER_FILENAME
        assert not (wiki_root / batch_state.RECONCILE_LEDGER_FILENAME).exists()

    def test_b_a_legacy_ledger_is_migrated_with_every_record_preserved(
        self, tmp_path: Path, open_over: Any
    ) -> None:
        """Fails on today's code: before issue athenaeum#2469,
        ``reconcile_ledger_path`` resolved into ``wiki_root`` by default and
        only fell back to a legacy cache-dir file gated by bare ``exists()``
        -- it never copied records anywhere and never removed the old
        file."""
        wiki_root, cache_dir = self._roots(tmp_path)
        legacy = wiki_root / batch_state.RECONCILE_LEDGER_FILENAME
        legacy.write_text(
            '{"v":1,"batch_id":"a"}\n{"v":1,"batch_id":"b"}\n',
            encoding="utf-8",
        )

        resolved = batch_state.reconcile_ledger_path(
            open_over(wiki_root.parent), cache_dir=cache_dir
        )

        assert resolved == cache_dir / batch_state.RECONCILE_LEDGER_FILENAME
        assert not legacy.exists()
        assert resolved.read_text(encoding="utf-8").splitlines() == [
            '{"v":1,"batch_id":"a"}',
            '{"v":1,"batch_id":"b"}',
        ]

    def test_c_running_the_migration_twice_changes_nothing(
        self, tmp_path: Path, open_over: Any
    ) -> None:
        wiki_root, cache_dir = self._roots(tmp_path)
        legacy = wiki_root / batch_state.RECONCILE_LEDGER_FILENAME
        legacy.write_text('{"v":1,"batch_id":"a"}\n', encoding="utf-8")

        first = batch_state.reconcile_ledger_path(open_over(wiki_root.parent), cache_dir=cache_dir)
        first_content = first.read_text(encoding="utf-8")

        second = batch_state.reconcile_ledger_path(open_over(wiki_root.parent), cache_dir=cache_dir)

        assert second == first
        assert second.read_text(encoding="utf-8") == first_content
        assert not legacy.exists()

    def test_d_a_legacy_file_with_only_a_header_line_does_not_raise(
        self, tmp_path: Path, open_over: Any
    ) -> None:
        """A legacy file that carries bytes but no parseable record (a
        header/garbage line, or an entirely empty file) must not make the
        resolver raise."""
        wiki_root, cache_dir = self._roots(tmp_path)
        legacy = wiki_root / batch_state.RECONCILE_LEDGER_FILENAME
        legacy.write_text("# batch reconcile ledger\n", encoding="utf-8")

        resolved = batch_state.reconcile_ledger_path(
            open_over(wiki_root.parent), cache_dir=cache_dir
        )

        assert resolved == cache_dir / batch_state.RECONCILE_LEDGER_FILENAME
        assert not legacy.exists()
        assert resolved.read_text(encoding="utf-8") == "# batch reconcile ledger\n"

        # An entirely empty legacy file (no bytes at all) is equally inert:
        # _has_migrated_content excludes it, so it is left in place.
        second = tmp_path / "second"
        second.mkdir()
        wiki_root2, cache_dir2 = self._roots(second)
        empty_legacy = wiki_root2 / batch_state.RECONCILE_LEDGER_FILENAME
        empty_legacy.write_text("", encoding="utf-8")

        resolved2 = batch_state.reconcile_ledger_path(
            open_over(wiki_root2.parent), cache_dir=cache_dir2
        )

        assert resolved2 == cache_dir2 / batch_state.RECONCILE_LEDGER_FILENAME
        assert empty_legacy.exists()
        assert empty_legacy.stat().st_size == 0

    def test_two_concurrent_migration_attempts_do_not_duplicate_records(
        self, tmp_path: Path
    ) -> None:
        """Simulates two processes racing the same legacy file via the
        shared migration helper: one wins the atomic-rename claim, the other
        loses it. Both must complete without raising, and the record must
        land in the cache-dir file exactly once."""
        import threading

        from athenaeum.storage import facade_for
        from athenaeum.storage.legacy_ledger import migrate_legacy_ledger

        wiki_root, cache_dir = self._roots(tmp_path)
        legacy = wiki_root / batch_state.RECONCILE_LEDGER_FILENAME
        legacy.write_text('{"v":1,"batch_id":"a"}\n', encoding="utf-8")
        new_path = cache_dir / batch_state.RECONCILE_LEDGER_FILENAME

        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def attempt() -> None:
            barrier.wait()
            try:
                migrate_legacy_ledger(legacy, new_path, open_store=facade_for)
            except BaseException as exc:  # noqa: BLE001 - captured for the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        assert not legacy.exists()
        assert new_path.read_text(encoding="utf-8").splitlines() == [
            '{"v":1,"batch_id":"a"}',
        ]
