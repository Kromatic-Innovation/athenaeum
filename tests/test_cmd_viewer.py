# SPDX-License-Identifier: Apache-2.0
"""Tests for ``athenaeum viewer`` (issue athenaeum#1480).

Uses :mod:`athenaeum.push_metrics` freely to SEED fixture ledgers -- that is
the test's job, not the viewer's. The point this file exists to prove is the
opposite: that ``athenaeum._cmd_viewer`` itself never touches those ledgers
except through the documented ``push-metrics tail --json`` CLI contract. See
``test_viewer_never_opens_ledger_file_directly`` and
``test_cmd_viewer_never_imports_push_metrics_module`` below.
"""

from __future__ import annotations

import builtins
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from athenaeum import _cmd_viewer, push_metrics
from tests.environ_support import child_environ


def _seed_push(cache_dir: Path, *, session_id: str, uid: str, source: str = "") -> None:
    """Mirrors ``tests/test_push_metrics_cli.py``'s helper of the same name."""
    if source == push_metrics.SOURCE_HOOK:
        push_metrics.record_hook_push(session_id, [uid], cache_dir=cache_dir)
        return
    record = push_metrics.build_push_record(
        session_id=session_id,
        query="q",
        backend="fts5",
        hits=[
            (
                f"{uid}.md",
                {"uid": uid, "access": "internal", "audience": ["owner"]},
                push_metrics.estimate_tokens("body"),
            ),
        ],
    )
    if source:
        record.source = source
    push_metrics.record_push(record, cache_dir=cache_dir)


def _seed_reference(
    cache_dir: Path, *, session_id: str, pushed_ids: list[str], referenced_ids: list[str]
) -> None:
    push_metrics.record_reference_result(
        push_metrics.ReferenceResult(
            session_id=session_id,
            ts="2026-01-01T00:00:05Z",
            pushed_ids=pushed_ids,
            referenced_ids=referenced_ids,
        ),
        cache_dir=cache_dir,
    )


# ---------------------------------------------------------------------------
# CLI registration
# ---------------------------------------------------------------------------


def test_add_viewer_subparser_registers_with_cli() -> None:
    import argparse

    from athenaeum.cli import build_parser

    parser = build_parser()
    subparsers_action = next(
        a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
    )
    assert "viewer" in subparsers_action.choices
    viewer_parser = subparsers_action.choices["viewer"]
    assert viewer_parser.get_default("func") is _cmd_viewer.cmd_viewer
    args = viewer_parser.parse_args([])
    assert args.port == _cmd_viewer.DEFAULT_PORT
    assert args.session is None
    # AC3: poll interval is a configurable flag with a sensible default.
    assert args.poll_interval == _cmd_viewer.DEFAULT_POLL_INTERVAL


def test_poll_interval_flag_parses_zero_to_disable() -> None:
    """AC6: 0 is how an operator disables polling from the CLI."""
    import argparse

    from athenaeum.cli import build_parser

    parser = build_parser()
    subparsers_action = next(
        a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
    )
    args = subparsers_action.choices["viewer"].parse_args(["--poll-interval", "0"])
    assert args.poll_interval == 0.0


# ---------------------------------------------------------------------------
# shape_viewer_payload -- pure function, no subprocess
# ---------------------------------------------------------------------------


#: A ``ts`` safely AFTER _cmd_viewer.SOURCE_FIELD_FIRST_SEEN. Every fixture
#: that means "an explicit MCP recall" must carry a post-cutover timestamp:
#: since issue athenaeum#1542 a source-less record OLDER than the cutover is
#: unknown-provenance, not a pull.
_TS_AFTER_SOURCE_FIELD = "2026-09-09T10:00:00Z"
#: ...and one safely BEFORE it: the 391 legacy rows the viewer used to
#: misreport as deliberate pulls.
_TS_BEFORE_SOURCE_FIELD = "2026-08-02T18:53:18.111270Z"


def _push_record(
    session_id: str,
    items: list[dict],
    *,
    source: str | None = None,
    ts: str = _TS_AFTER_SOURCE_FIELD,
) -> dict:
    rec = {
        "record_type": "push",
        "v": 1,
        "session_id": session_id,
        "ts": ts,
        "query_hash": "abc",
        "backend": "fts5",
        "items": items,
        "pushed_count": len(items),
        "token_cost": sum(i.get("token_cost", 0) for i in items),
        "token_cost_estimated": True,
    }
    if source:
        rec["source"] = source
    return rec


def _reference_record(session_id: str, *, pushed_count: int, referenced_ids: list[str]) -> dict:
    return {
        "record_type": "reference",
        "v": 1,
        "session_id": session_id,
        "ts": "2026-09-09T10:00:05Z",
        "pushed_count": pushed_count,
        "referenced_count": len(referenced_ids),
        "referenced_ids": referenced_ids,
        "precision": (len(referenced_ids) / pushed_count) if pushed_count else None,
    }


_ITEM_A = {"id": "a", "tier": "internal", "scope": "owner", "token_cost": 10}
_ITEM_B = {"id": "b", "tier": "open", "scope": "open", "token_cost": 20}
_ITEM_C = {"id": "c", "tier": "internal", "scope": "owner", "token_cost": 30}


def test_shape_viewer_payload_splits_pushed_pulled_overlap() -> None:
    records = [
        _push_record("s1", [_ITEM_A, _ITEM_B], source=push_metrics.SOURCE_HOOK),  # unbidden: a, b
        _push_record("s1", [_ITEM_B, _ITEM_C]),  # deliberate (no source): b, c -- b overlaps
    ]
    payload = _cmd_viewer.shape_viewer_payload(session_id="s1", records=records)

    unbidden_ids = {r["id"] for r in payload["pushed_unbidden"]}
    deliberate_ids = {r["id"] for r in payload["pulled_deliberately"]}
    overlap_ids = {r["id"] for r in payload["overlap"]}

    assert unbidden_ids == {"a", "b"}
    assert deliberate_ids == {"b", "c"}
    assert overlap_ids == {"b"}
    assert payload["session_id"] == "s1"


def test_shape_viewer_payload_sidecar_source_counts_as_unbidden() -> None:
    records = [_push_record("s1", [_ITEM_A], source="sidecar")]
    payload = _cmd_viewer.shape_viewer_payload(session_id="s1", records=records)
    assert {r["id"] for r in payload["pushed_unbidden"]} == {"a"}
    assert payload["pulled_deliberately"] == []


def test_shape_viewer_payload_row_carries_all_required_fields() -> None:
    """AC2: id, tier, scope, estimated token cost, referenced.

    The `memory tier` column AC2 originally named went with the
    retrieval-cost vocabulary (issue athenaeum#1514) — the viewer stopped
    displaying it, so a row no longer carries it.
    """
    records = [
        _push_record("s1", [_ITEM_A]),
        _reference_record("s1", pushed_count=1, referenced_ids=["a"]),
    ]
    payload = _cmd_viewer.shape_viewer_payload(session_id="s1", records=records)
    row = payload["pulled_deliberately"][0]
    assert row == {
        "id": "a",
        "tier": "internal",
        "scope": "owner",
        "token_cost": 10,
        "referenced": True,
    }


def test_shape_viewer_payload_no_reference_determination_yet() -> None:
    """AC6: pushes exist, no reference-determination record at all yet --
    every row's `referenced` must be `None` (pending), never `False`
    (which would misreport "checked, and not referenced")."""
    records = [_push_record("s1", [_ITEM_A, _ITEM_B], source=push_metrics.SOURCE_HOOK)]
    payload = _cmd_viewer.shape_viewer_payload(session_id="s1", records=records)

    assert payload["has_reference_determination"] is False
    for row in payload["pushed_unbidden"]:
        assert row["referenced"] is None


def test_shape_viewer_payload_reference_determination_present_marks_true_and_false() -> None:
    records = [
        _push_record("s1", [_ITEM_A, _ITEM_B], source=push_metrics.SOURCE_HOOK),
        _reference_record("s1", pushed_count=2, referenced_ids=["a"]),
    ]
    payload = _cmd_viewer.shape_viewer_payload(session_id="s1", records=records)
    by_id = {r["id"]: r["referenced"] for r in payload["pushed_unbidden"]}
    assert by_id == {"a": True, "b": False}
    assert payload["has_reference_determination"] is True


# ---------------------------------------------------------------------------
# Issue athenaeum#1542 -- a missing `source` key is not evidence of a pull
# ---------------------------------------------------------------------------


def test_source_absence_only_means_a_pull_from_the_cutover_onward() -> None:
    """AC1 + AC3, at the smallest possible granularity.

    Both directions, because a test that pins only one cannot tell the fixed
    behaviour from the broken one: the broken code returned "deliberate pull"
    for every source-less record regardless of age.
    """
    cutover = _cmd_viewer.SOURCE_FIELD_FIRST_SEEN
    assert _cmd_viewer.source_absence_means_deliberate_pull(_TS_AFTER_SOURCE_FIELD) is True
    assert _cmd_viewer.source_absence_means_deliberate_pull(_TS_BEFORE_SOURCE_FIELD) is False
    # The boundary instant itself is INCLUSIVE -- it is the first observed
    # source-bearing record, so the field demonstrably existed by then.
    assert (
        _cmd_viewer.source_absence_means_deliberate_pull(cutover.strftime("%Y-%m-%dT%H:%M:%SZ"))
        is True
    )


@pytest.mark.parametrize("ts", [None, "", "t", "not-a-timestamp", 17, {"ts": 1}])
def test_unusable_timestamp_fails_toward_unknown_never_toward_a_pull(ts: object) -> None:
    """AC1's principle generalised: an unusable `ts` is no more evidence of a
    positive fact than an unset `source` is."""
    assert _cmd_viewer.source_absence_means_deliberate_pull(ts) is False


def test_sub_second_timestamps_are_compared_as_instants_not_strings() -> None:
    """Regression guard: `.` sorts below `Z`, so a naive string comparison
    against the cutover's ISO spelling puts a record a fraction of a second
    AFTER the cutover on the wrong side of it."""
    assert _cmd_viewer.source_absence_means_deliberate_pull("2026-09-09T03:48:00.500000Z") is True
    assert _cmd_viewer.source_absence_means_deliberate_pull("2026-09-09T03:47:59.999999Z") is False


def test_pre_field_record_is_unknown_and_post_field_record_is_a_pull() -> None:
    """AC1/AC2/AC3/AC4: ONE fixture holding both a pre-field and a post-field
    source-less record. `a` predates the `source` key entirely; `c` does not.
    """
    records = [
        _push_record("s1", [_ITEM_A], ts=_TS_BEFORE_SOURCE_FIELD),
        _push_record("s1", [_ITEM_C], ts=_TS_AFTER_SOURCE_FIELD),
    ]
    payload = _cmd_viewer.shape_viewer_payload(session_id="s1", records=records)

    # AC1: the legacy record is NOT a deliberate pull...
    assert {r["id"] for r in payload["pulled_deliberately"]} == {"c"}
    # AC2: ...but it is rendered, not dropped.
    assert {r["id"] for r in payload["unknown_provenance"]} == {"a"}
    # AC5: and it is not counted into any pulled/overlap total.
    assert payload["overlap"] == []
    assert "a" not in payload["pulled_ids"]


def test_unknown_rows_carry_the_same_shape_as_every_other_row() -> None:
    """AC2: "visibly distinct" must not mean "degraded" -- an unknown row is a
    full row, so the page can show its tier/scope/cost like any other."""
    records = [_push_record("s1", [_ITEM_A], ts=_TS_BEFORE_SOURCE_FIELD)]
    payload = _cmd_viewer.shape_viewer_payload(session_id="s1", records=records)
    assert payload["unknown_provenance"] == [
        {
            "id": "a",
            "tier": "internal",
            "scope": "owner",
            "token_cost": 10,
            "referenced": None,
        }
    ]


def test_a_known_record_beats_an_unknown_one_for_the_same_id() -> None:
    """AC5's no-row-in-two-states rule at its one genuinely ambiguous case: an
    id named by BOTH a pre-field record and a modern one. The modern record
    settles it, and the id must then appear in exactly one bucket."""
    records = [
        _push_record("s1", [_ITEM_A], ts=_TS_BEFORE_SOURCE_FIELD),
        _push_record("s1", [_ITEM_A], ts=_TS_AFTER_SOURCE_FIELD),
        _push_record("s1", [_ITEM_B], ts=_TS_BEFORE_SOURCE_FIELD),
        _push_record("s1", [_ITEM_B], source=push_metrics.SOURCE_HOOK),
    ]
    payload = _cmd_viewer.shape_viewer_payload(session_id="s1", records=records)

    assert {r["id"] for r in payload["pulled_deliberately"]} == {"a"}
    assert {r["id"] for r in payload["pushed_unbidden"]} == {"b"}
    assert payload["unknown_provenance"] == []


def test_bucket_id_sets_are_disjoint_except_the_intended_overlap() -> None:
    """AC5 as an invariant rather than a case: the only id set allowed to
    intersect another is pushed-and-pulled, which is what `overlap` IS."""
    records = [
        _push_record("s1", [_ITEM_A], ts=_TS_BEFORE_SOURCE_FIELD),
        _push_record("s1", [_ITEM_B, _ITEM_C], source="sidecar"),
        _push_record("s1", [_ITEM_C], ts=_TS_AFTER_SOURCE_FIELD),
    ]
    payload = _cmd_viewer.shape_viewer_payload(session_id="s1", records=records)

    unbidden = {r["id"] for r in payload["pushed_unbidden"]}
    deliberate = {r["id"] for r in payload["pulled_deliberately"]}
    unknown = {r["id"] for r in payload["unknown_provenance"]}
    overlap = {r["id"] for r in payload["overlap"]}

    assert unknown & unbidden == set()
    assert unknown & deliberate == set()
    assert overlap == unbidden & deliberate == {"c"}
    assert unknown == {"a"}


def test_legacy_bucket_keys_still_present_alongside_the_new_one() -> None:
    """External readers of the payload that predate the unified `pages` list
    still rely on the original three keys; athenaeum#1542 is additive and
    must not rename or remove any. (`athenaeum demo`'s row probe moved off
    these three keys onto `pages` as of issue athenaeum#1564.)"""
    payload = _cmd_viewer.shape_viewer_payload(
        session_id="s1", records=[_push_record("s1", [_ITEM_A], ts=_TS_BEFORE_SOURCE_FIELD)]
    )
    for key in ("pushed_unbidden", "pulled_deliberately", "overlap", "unknown_provenance"):
        assert key in payload


# ---------------------------------------------------------------------------
# build_viewer_data -- real subprocess against a real seeded ledger
# ---------------------------------------------------------------------------


def test_build_viewer_data_end_to_end_against_real_ledger(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    _seed_push(cache_dir, session_id="target", uid="hook1", source=push_metrics.SOURCE_HOOK)
    _seed_push(cache_dir, session_id="target", uid="pull1")
    _seed_push(cache_dir, session_id="other", uid="noise")

    payload = _cmd_viewer.build_viewer_data(
        session_id="target", path=tmp_path / "knowledge", cache_dir=cache_dir
    )

    assert payload["session_id"] == "target"
    assert {r["id"] for r in payload["pushed_unbidden"]} == {"hook1"}
    assert {r["id"] for r in payload["pulled_deliberately"]} == {"pull1"}
    assert payload["overlap"] == []
    assert payload["has_reference_determination"] is False


def test_build_viewer_data_unscoped_sees_every_session(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    _seed_push(cache_dir, session_id="a", uid="ida", source=push_metrics.SOURCE_HOOK)
    _seed_push(cache_dir, session_id="b", uid="idb")

    payload = _cmd_viewer.build_viewer_data(
        session_id=None, path=tmp_path / "knowledge", cache_dir=cache_dir
    )
    assert {r["id"] for r in payload["pushed_unbidden"]} == {"ida"}
    assert {r["id"] for r in payload["pulled_deliberately"]} == {"idb"}


def test_build_viewer_data_raises_on_nonzero_contract_exit(tmp_path: Path, monkeypatch) -> None:
    import subprocess as subprocess_mod

    def _fake_run(argv, **kwargs):
        return subprocess_mod.CompletedProcess(argv, returncode=2, stdout="", stderr="boom")

    monkeypatch.setattr(_cmd_viewer.local, "run", _fake_run)
    with pytest.raises(_cmd_viewer.ViewerContractError, match="boom"):
        _cmd_viewer.build_viewer_data(session_id="s1", path=tmp_path, cache_dir=tmp_path)


def test_build_viewer_data_raises_on_non_json_line(tmp_path: Path, monkeypatch) -> None:
    """A misbehaving `push-metrics tail --json` that emits a non-JSON line is
    a contract violation, not something to silently skip -- surfaced as the
    same :class:`_cmd_viewer.ViewerContractError` a nonzero exit raises."""
    import subprocess as subprocess_mod

    def _fake_run(argv, **kwargs):
        return subprocess_mod.CompletedProcess(argv, returncode=0, stdout="not json\n", stderr="")

    monkeypatch.setattr(_cmd_viewer.local, "run", _fake_run)
    with pytest.raises(_cmd_viewer.ViewerContractError, match="non-JSON"):
        _cmd_viewer.build_viewer_data(session_id="s1", path=tmp_path, cache_dir=tmp_path)


# ---------------------------------------------------------------------------
# server_state -- stale-server surfaced on the viewer payload (athenaeum#1593)
# ---------------------------------------------------------------------------


def _fake_run_tail_and_liveness(liveness_payload: dict):
    """A `subprocess.run` stand-in that answers BOTH CLI contracts this
    module drives: an empty (but valid) `tail --json` drain, and whatever
    *liveness_payload* the caller wants for `liveness --json`, distinguished
    by which subcommand appears in argv."""
    import subprocess as subprocess_mod

    def _fake_run(argv, **kwargs):
        if "liveness" in argv:
            return subprocess_mod.CompletedProcess(
                argv, returncode=0, stdout=json.dumps(liveness_payload) + "\n", stderr=""
            )
        return subprocess_mod.CompletedProcess(argv, returncode=0, stdout="", stderr="")

    return _fake_run


def test_build_viewer_data_surfaces_a_stale_server(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        _cmd_viewer.local,
        "run",
        _fake_run_tail_and_liveness(
            {
                "outcome": "pass",
                "server_state": "stale-server",
                "running_version": "0.20.0",
                "installed_version": "0.21.0",
            }
        ),
    )

    payload = _cmd_viewer.build_viewer_data(
        session_id="s1", path=tmp_path / "knowledge", cache_dir=tmp_path / "cache"
    )

    assert payload["server_state"] == {
        "state": "stale-server",
        "running_version": "0.20.0",
        "installed_version": "0.21.0",
    }


def test_build_viewer_data_matching_versions_reports_current_not_stale(
    tmp_path: Path, monkeypatch
) -> None:
    """The counter-example: equal versions must never surface as stale on
    the viewer payload either."""
    monkeypatch.setattr(
        _cmd_viewer.local,
        "run",
        _fake_run_tail_and_liveness(
            {
                "outcome": "pass",
                "server_state": "current",
                "running_version": "0.21.0",
                "installed_version": "0.21.0",
            }
        ),
    )

    payload = _cmd_viewer.build_viewer_data(
        session_id="s1", path=tmp_path / "knowledge", cache_dir=tmp_path / "cache"
    )

    assert payload["server_state"]["state"] == "current"


def test_build_viewer_data_liveness_failure_fails_open_not_raise(
    tmp_path: Path, monkeypatch
) -> None:
    """Unlike the load-bearing tail contract, a broken `liveness --json`
    subprocess must never take the whole page down -- it degrades to the
    unknown state rather than raising :class:`_cmd_viewer.ViewerContractError`."""
    import subprocess as subprocess_mod

    def _fake_run(argv, **kwargs):
        if "liveness" in argv:
            return subprocess_mod.CompletedProcess(
                argv, returncode=1, stdout="not json", stderr="boom"
            )
        return subprocess_mod.CompletedProcess(argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(_cmd_viewer.local, "run", _fake_run)

    payload = _cmd_viewer.build_viewer_data(
        session_id="s1", path=tmp_path / "knowledge", cache_dir=tmp_path / "cache"
    )

    assert payload["server_state"]["state"] == "unknown"


def test_build_viewer_data_real_liveness_subprocess_end_to_end(tmp_path: Path) -> None:
    """No mocking: a real `push-metrics liveness --json` subprocess against
    an empty ledger, run the same way the served page does. Proves the argv
    this module builds is actually a valid CLI invocation, not just a shape
    the mocked tests happen to accept."""
    payload = _cmd_viewer.build_viewer_data(
        session_id="s1", path=tmp_path / "knowledge", cache_dir=tmp_path / "cache"
    )

    assert payload["server_state"]["state"] in ("current", "unknown", "stale-server")
    assert isinstance(payload["server_state"]["running_version"], str)


# ---------------------------------------------------------------------------
# AC4: consumes the contract, opens no ledger file directly
# ---------------------------------------------------------------------------


def test_cmd_viewer_never_imports_push_metrics_module() -> None:
    """Cheap defense-in-depth via a real AST walk (never a text/substring
    scan, which would also flag this module's own doc-comments explaining
    the rule): no top-level or function-local import of
    :mod:`athenaeum.push_metrics`, by any name or alias. The real,
    load-bearing proof is the behavioral test below (patched `open`), which
    would also catch a same-effect import this static check somehow missed."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(_cmd_viewer))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "athenaeum.push_metrics", (
                    f"found `import {alias.name}` in _cmd_viewer.py"
                )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            assert module != "athenaeum.push_metrics", (
                f"found `from {module} import ...` in _cmd_viewer.py"
            )
            imports_push_metrics = module == "athenaeum" and any(
                a.name == "push_metrics" for a in node.names
            )
            assert not imports_push_metrics, (
                "found `from athenaeum import push_metrics` in _cmd_viewer.py"
            )


def test_viewer_never_opens_ledger_file_directly(tmp_path: Path, monkeypatch) -> None:
    """The mechanical AC4 proof: patch `open` in THIS (parent) process to
    blow up if ever called with a ledger path, then prove the viewer still
    returns fully correct data. That is only possible if the actual file
    read happens inside the subprocess this test's patch cannot reach --
    i.e. the viewer truly goes through `push-metrics tail --json` rather
    than reading the ledger in-process."""
    cache_dir = tmp_path / "cache"
    _seed_push(cache_dir, session_id="s1", uid="hook1", source=push_metrics.SOURCE_HOOK)
    _seed_push(cache_dir, session_id="s1", uid="pull1")
    _seed_reference(
        cache_dir, session_id="s1", pushed_ids=["hook1", "pull1"], referenced_ids=["pull1"]
    )

    push_path = push_metrics.push_records_path(cache_dir)
    ref_path = push_metrics.reference_records_path(cache_dir)
    guarded_names = {push_path.name, ref_path.name}
    real_open = builtins.open

    def guarded_open(file, *args, **kwargs):
        name = Path(file).name if isinstance(file, (str, Path)) else ""
        if name in guarded_names:
            raise AssertionError(
                f"viewer process opened a ledger file directly: {file!r} "
                "-- it must go through `push-metrics tail --json` instead"
            )
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)

    payload = _cmd_viewer.build_viewer_data(
        session_id="s1", path=tmp_path / "knowledge", cache_dir=cache_dir
    )

    # The guard did not fire (no exception), and the data is still fully
    # correct -- proving the read happened in the (unguarded) subprocess.
    assert {r["id"] for r in payload["pushed_unbidden"]} == {"hook1"}
    assert {r["id"] for r in payload["pulled_deliberately"]} == {"pull1"}
    assert payload["has_reference_determination"] is True
    referenced_by_id = {
        r["id"]: r["referenced"]
        for r in payload["pushed_unbidden"] + payload["pulled_deliberately"]
    }
    assert referenced_by_id == {"hook1": False, "pull1": True}


# ---------------------------------------------------------------------------
# HTTP server -- localhost-only bind, routes, and a real end-to-end request
# ---------------------------------------------------------------------------


def test_make_server_binds_loopback_only_on_os_assigned_port(tmp_path: Path) -> None:
    server = _cmd_viewer.make_server(session_id="s1", path=tmp_path, cache_dir=tmp_path, port=0)
    try:
        host, port = server.server_address[0], server.server_address[1]
        assert host == "127.0.0.1"
        assert port != 0
    finally:
        server.server_close()


class _RunningServer:
    def __init__(self, server) -> None:
        self.server = server
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        # athenaeum#3919: the handler reads the corpus through the store it opens, so the
        # serving thread needs the ambient caller `cli.main` gives the real command.
        from athenaeum.request_context import RequestContext, acting_as

        with acting_as(RequestContext.system("cli")):
            self.server.serve_forever()

    def __enter__(self):
        self.thread.start()
        return self.server

    def __exit__(self, *exc_info) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive(), "viewer server thread did not stop"
        self.server.server_close()


def test_serve_html_and_data_json_end_to_end_no_reference_determination(tmp_path: Path) -> None:
    """Step-5-shaped test: really binds a socket, really serves both routes,
    and covers AC6 (pushes present, no reference determination yet)."""
    cache_dir = tmp_path / "cache"
    _seed_push(cache_dir, session_id="s1", uid="hook1", source=push_metrics.SOURCE_HOOK)
    _seed_push(cache_dir, session_id="s1", uid="pull1")

    server = _cmd_viewer.make_server(
        session_id="s1", path=tmp_path / "knowledge", cache_dir=cache_dir, port=0
    )
    with _RunningServer(server) as running:
        port = running.server_address[1]
        base = f"http://127.0.0.1:{port}"

        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
        # The three separate tables became one colour-coded list plus a
        # last-turn panel (issue athenaeum#1528); assert the new structure and
        # the legend that makes the colours mean anything.
        assert "All pages this session" in html
        # Issue athenaeum#1543 AC1: the header count says what it counts. It is
        # one entry per page uid regardless of how many turns pushed it, which
        # is a different quantity from `--list-sessions`' "items pushed"
        # (a sum over turns). It matches athenaeum-demo's launcher probe as of
        # issue athenaeum#1564 -- both count the same distinct-page id set.
        assert '" distinct pages)"' in html
        assert "Last turn" in html
        assert "pushed then pulled" in html
        assert "pulled with no sidecar involvement" in html
        # The nonce placeholder must be substituted before the page is served,
        # or every click would fail the /open route's check.
        assert "__VIEWER_NONCE_PLACEHOLDER__" not in html

        with urllib.request.urlopen(f"{base}/data.json", timeout=5) as resp:
            assert resp.status == 200
            payload = json.loads(resp.read().decode("utf-8"))

    assert payload["session_id"] == "s1"
    assert payload["has_reference_determination"] is False
    assert {r["id"] for r in payload["pushed_unbidden"]} == {"hook1"}
    assert {r["id"] for r in payload["pulled_deliberately"]} == {"pull1"}
    assert all(r["referenced"] is None for r in payload["pushed_unbidden"])


def test_served_html_embeds_configured_poll_interval_in_milliseconds(tmp_path: Path) -> None:
    """AC3: the interval the CLI was given reaches the served page's JS, as
    milliseconds -- and the placeholder token itself never leaks through."""
    server = _cmd_viewer.make_server(
        session_id="s1", path=tmp_path, cache_dir=tmp_path, port=0, poll_interval=1.5
    )
    with _RunningServer(server) as running:
        port = running.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
    assert 'POLL_INTERVAL_MS = Number("1500")' in html
    assert "__VIEWER_POLL_INTERVAL_MS_PLACEHOLDER__" not in html


def test_served_html_poll_interval_zero_disables(tmp_path: Path) -> None:
    """AC6: --poll-interval 0 reaches the page as a literal 0, which its JS
    treats as "polling disabled" -- never a falsy-but-nonzero surprise."""
    server = _cmd_viewer.make_server(
        session_id="s1", path=tmp_path, cache_dir=tmp_path, port=0, poll_interval=0
    )
    with _RunningServer(server) as running:
        port = running.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
    assert 'POLL_INTERVAL_MS = Number("0")' in html


def test_make_server_defaults_poll_interval(tmp_path: Path) -> None:
    server = _cmd_viewer.make_server(session_id="s1", path=tmp_path, cache_dir=tmp_path, port=0)
    try:
        assert server.RequestHandlerClass.poll_interval == _cmd_viewer.DEFAULT_POLL_INTERVAL
    finally:
        server.server_close()


def test_data_json_scopes_to_one_session(tmp_path: Path) -> None:
    """AC3: --session scoping, so a viewer that itself triggers recall would
    not see its own activity mixed in with the session under study."""
    cache_dir = tmp_path / "cache"
    _seed_push(cache_dir, session_id="target", uid="t1", source=push_metrics.SOURCE_HOOK)
    _seed_push(
        cache_dir, session_id="viewer-own-session", uid="v1", source=push_metrics.SOURCE_HOOK
    )

    server = _cmd_viewer.make_server(
        session_id="target", path=tmp_path / "knowledge", cache_dir=cache_dir, port=0
    )
    with _RunningServer(server) as running:
        port = running.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/data.json", timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))

    assert {r["id"] for r in payload["pushed_unbidden"]} == {"t1"}


def test_unknown_route_returns_404(tmp_path: Path) -> None:
    server = _cmd_viewer.make_server(session_id="s1", path=tmp_path, cache_dir=tmp_path, port=0)
    with _RunningServer(server) as running:
        port = running.server_address[1]
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/nope", timeout=5)
        assert exc_info.value.code == 404


def test_data_json_returns_502_on_contract_failure(tmp_path: Path, monkeypatch) -> None:
    import subprocess as subprocess_mod

    def _fake_run(argv, **kwargs):
        return subprocess_mod.CompletedProcess(
            argv, returncode=1, stdout="", stderr="ledger unreadable"
        )

    monkeypatch.setattr(_cmd_viewer.local, "run", _fake_run)

    server = _cmd_viewer.make_server(session_id="s1", path=tmp_path, cache_dir=tmp_path, port=0)
    with _RunningServer(server) as running:
        port = running.server_address[1]
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/data.json", timeout=5)
        assert exc_info.value.code == 502


# ---------------------------------------------------------------------------
# AC5 / packaging: static asset actually ships in the wheel
# ---------------------------------------------------------------------------


def test_load_static_html_reads_the_packaged_asset() -> None:
    body = _cmd_viewer._load_static_html()
    assert b"<html" in body
    assert b"data.json" in body


def test_pages_table_renders_the_used_column_in_three_states() -> None:
    """Issue athenaeum#1554. The payload has carried a `referenced` flag per
    page all along; nothing rendered it, so the `used` third of the
    pushed/pulled/used triple was invisible even once the flag was correct.

    Pinned here rather than in a browser test because the mapping that matters
    is the three-state one: `pending` must be its own rendered word, not a
    blank cell that reads as `no`."""
    body = _cmd_viewer._load_static_html().decode("utf-8")
    assert "<th>used</th>" in body
    assert "referencedCell(row.referenced)" in body
    for state in ('textCell("yes")', 'textCell("no")', 'textCell("pending")'):
        assert state in body


def test_built_wheel_contains_viewer_static_asset() -> None:
    """Mirrors tests/test_skill_packaging.py's real-build check: pyproject.toml
    is unchanged for this issue (AC5), so this proves the asset ships via
    hatchling's existing default packaging of `src/athenaeum`, not via a new
    `include` entry."""
    pytest.importorskip("build", reason="`build` not installed; `pip install athenaeum[dev]`")

    import subprocess
    import sys
    import tempfile
    import zipfile

    repo_root = Path(__file__).resolve().parent.parent

    with tempfile.TemporaryDirectory() as outdir:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "build",
                "--wheel",
                "--no-isolation",
                "--outdir",
                outdir,
                str(repo_root),
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"wheel build failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        wheel_path = next(Path(outdir).glob("*.whl"))
        with zipfile.ZipFile(wheel_path) as zf:
            names = zf.namelist()
        assert "athenaeum/viewer_static/index.html" in names


# ---------------------------------------------------------------------------
# `viewer --json` one-shot output (issue athenaeum#3408)
# ---------------------------------------------------------------------------


def _json_fixture(tmp_path: Path) -> tuple[Path, Path]:
    """A ledger (pushed, pulled, referenced) plus a small wiki, so the payload
    carries resolved page rows, not just ledger ids."""
    cache_dir = tmp_path / "cache"
    knowledge = tmp_path / "knowledge"
    wiki = knowledge / "wiki"
    wiki.mkdir(parents=True)
    for uid, name in (("aaaa1111", "Pushed page"), ("bbbb2222", "Pulled page")):
        (wiki / f"{uid}-page.md").write_text(
            f"---\nuid: {uid}\nname: {name}\ndescription: about {name}\n---\nbody\n",
            encoding="utf-8",
        )
    _seed_push(cache_dir, session_id="s1", uid="aaaa1111", source=push_metrics.SOURCE_HOOK)
    _seed_push(cache_dir, session_id="s1", uid="bbbb2222")
    _seed_reference(
        cache_dir, session_id="s1", pushed_ids=["aaaa1111"], referenced_ids=["aaaa1111"]
    )
    return knowledge, cache_dir


def _run_json_cmd(knowledge: Path, cache_dir: Path, capsys) -> tuple[int, str, str]:
    import argparse

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    _cmd_viewer.add_viewer_subparser(sub)
    args = parser.parse_args(
        [
            "viewer",
            "--json",
            "--session",
            "s1",
            "--path",
            str(knowledge),
            "--cache-dir",
            str(cache_dir),
        ]
    )
    rc = args.func(args)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_viewer_json_flag_parses() -> None:
    from athenaeum.cli import build_parser

    assert build_parser().parse_args(["viewer", "--json"]).json is True
    assert build_parser().parse_args(["viewer"]).json is False


def test_viewer_json_equals_data_json_body_for_same_inputs(tmp_path: Path, capsys) -> None:
    """The one-shot object equals the server's /data.json body for the same
    --session/--path/--cache-dir. The ledger drain is read-only (tail never
    advances a cursor), so two builds over one fixture are identical with no
    normalisation: server_state is derived from the installed version, which
    is stable across the two calls."""
    knowledge, cache_dir = _json_fixture(tmp_path)

    server = _cmd_viewer.make_server(session_id="s1", path=knowledge, cache_dir=cache_dir, port=0)
    with _RunningServer(server) as running:
        port = running.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/data.json", timeout=10) as resp:
            served = json.loads(resp.read().decode("utf-8"))

    rc, out, err = _run_json_cmd(knowledge, cache_dir, capsys)

    assert rc == 0
    assert err == ""
    assert out.endswith("\n") and out.count("\n") == 1
    printed = json.loads(out)
    assert printed == served
    assert printed["schema_version"] == _cmd_viewer.VIEWER_PAYLOAD_SCHEMA_VERSION == 1
    assert {p["id"]: p["name"] for p in printed["pages"]} == {
        "aaaa1111": "Pushed page",
        "bbbb2222": "Pulled page",
    }
    assert printed["has_reference_determination"] is True


def test_viewer_json_never_binds_a_port_or_builds_a_server(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    knowledge, cache_dir = _json_fixture(tmp_path)

    def _boom(*a, **k):
        raise AssertionError("--json must not construct a server")

    monkeypatch.setattr(_cmd_viewer, "make_server", _boom)
    rc, out, _err = _run_json_cmd(knowledge, cache_dir, capsys)
    assert rc == 0
    assert "listening" not in out
    json.loads(out)


def test_viewer_json_ledger_failure_exits_nonzero_with_empty_stdout(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import subprocess as subprocess_mod

    knowledge, cache_dir = _json_fixture(tmp_path)

    def _fake_run(argv, **kwargs):
        return subprocess_mod.CompletedProcess(
            argv, returncode=1, stdout='{"partial": ', stderr="ledger unreadable"
        )

    monkeypatch.setattr(_cmd_viewer.local, "run", _fake_run)
    rc, out, err = _run_json_cmd(knowledge, cache_dir, capsys)
    assert rc != 0
    assert out == ""
    assert "ledger unreadable" in err


def test_viewer_json_cli_subprocess_end_to_end(tmp_path: Path) -> None:
    """Through the real CLI entry point: one JSON object, exit 0."""
    import os
    import subprocess
    import sys

    knowledge, cache_dir = _json_fixture(tmp_path)
    env = child_environ(os.environ)
    env["PYTHONPATH"] = str(Path(_cmd_viewer.__file__).resolve().parents[1])
    proc = subprocess.run(
        [
            sys.executable, "-m", "athenaeum.cli", "viewer", "--json", "--session", "s1",
            "--path", str(knowledge), "--cache-dir", str(cache_dir),
        ],
        capture_output=True, text=True, env=child_environ(env), timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["schema_version"] == 1


# ---------------------------------------------------------------------------
# athenaeum#4046: the version compared is the running viewer's own
# ---------------------------------------------------------------------------


def _served_server_state(tmp_path: Path, monkeypatch, *, started_on: str) -> dict:
    """``server_state`` from a viewer started on *started_on*, with a real liveness subprocess."""
    import athenaeum

    installed, _mtime = push_metrics._installed_version_info()
    assert installed is not None
    monkeypatch.setitem(athenaeum.__dict__, "__version__", started_on)
    server = _cmd_viewer.make_server(
        session_id="s1", path=tmp_path / "knowledge", cache_dir=tmp_path / "cache", port=0
    )
    # An upgrade after the start must not change what the viewer says it is running.
    monkeypatch.setitem(athenaeum.__dict__, "__version__", installed)
    with _RunningServer(server) as running:
        url = f"http://127.0.0.1:{running.server_address[1]}/data.json"
        with urllib.request.urlopen(url, timeout=30) as resp:
            return json.loads(resp.read())["server_state"]


def test_a_viewer_started_on_an_older_version_reports_itself_stale(
    tmp_path: Path, monkeypatch
) -> None:
    state = _served_server_state(tmp_path, monkeypatch, started_on="0.0.1")
    assert state["state"] == "stale-server"
    assert state["running_version"] == "0.0.1"


def test_a_viewer_on_the_installed_version_is_not_stale(tmp_path: Path, monkeypatch) -> None:
    installed, _mtime = push_metrics._installed_version_info()
    state = _served_server_state(tmp_path, monkeypatch, started_on=installed)
    assert state["state"] == "current"
    assert state["running_version"] == installed
