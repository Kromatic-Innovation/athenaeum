# SPDX-License-Identifier: Apache-2.0
"""Tests for ``athenaeum intake check`` (athenaeum#3315)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from athenaeum import intake_check
from athenaeum.cli import main
from athenaeum.corrections import (
    compute_correction_id,
    find_correction_batches,
    process_correction_record,
)
from athenaeum.corrections_envelope import KNOWN_SCHEMA_VERSIONS, parse_batch_envelope
from athenaeum.intake import discover_raw_files
from athenaeum.storage import load_config
from tests.store_support import wiki_index

SCHEMA = json.loads(
    (Path(__file__).parent / "fixtures" / "intake_check_output.schema.json").read_text()
)

# Distinctive values that must never appear in any output.
S_VALUE = "sentinel-value-7f3a91"
S_SOURCE = "script:sentinel-source-2c8d40"
S_FIELD = "sentinel_field_9c1d52"
S_TYPE = "sentinel-type-4be217"
S_ID = "sentinel-id-5e0b68"
S_HANDLE = "sentinel-handle-d31f7a"
S_VERSION = 91827
S_BATCH = "sentinel-batch-61ac02"
SENTINELS = (S_VALUE, S_SOURCE, S_FIELD, S_TYPE, S_ID, S_HANDLE, str(S_VERSION), S_BATCH)

GOOD_NAME = "20260806T140211Z-9f3ac1d2"


def _envelope(**over: Any) -> dict[str, Any]:
    env = {
        "record": "batch",
        "schema_version": 1,
        "submitter": "delivery-monitor",
        "batch_id": S_BATCH,
        "created_at": "2026-08-06T14:02:11Z",
        "defaults": {},
    }
    env.update(over)
    return env


def _record(**over: Any) -> dict[str, Any]:
    rec = {
        "record": "correction",
        "target": {"uid": S_HANDLE},
        "op": "set",
        "field": "current_title",
        "value": S_VALUE,
        "source": S_SOURCE,
        "observed_at": "2026-08-06T05:58:40Z",
    }
    rec.update(over)
    return rec


def _jsonl(*objs: Any) -> str:
    return "\n".join(o if isinstance(o, str) else json.dumps(o) for o in objs) + "\n"


@pytest.fixture
def kb(tmp_path: Path, store: Any) -> Path:
    # The knowledge root is the root of the ``store`` fixture (athenaeum#3919).
    root = tmp_path
    (root / "wiki").mkdir(parents=True)
    (root / "raw" / "feed").mkdir(parents=True)
    (root / "athenaeum.yaml").write_text(
        "librarian:\n  corrections:\n    fields:\n"
        "      current_title:\n        shape: scalar\n        writers: [delivery-monitor]\n"
    )
    return root


def _prose(**fm: Any) -> str:
    meta = {"source": S_SOURCE, "type": "person", **fm}
    lines = [f"{k}: {v}" for k, v in meta.items() if v is not None]
    return "---\n" + "\n".join(lines) + f"\n---\n\nBody {S_VALUE}\n"


def _put(kb: Path, name: str, text: str) -> Path:
    p = kb / "raw" / "feed" / name
    p.write_text(text)
    return p


def _run(
    kb: Path, capsys: pytest.CaptureFixture[str], *targets: Path, json_mode: bool = False
) -> tuple[int, str, str]:
    argv = ["intake", "check", *map(str, targets), "--path", str(kb)]
    if json_mode:
        argv.append("--json")
    rc = main(argv)
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def _codes(report_json: dict[str, Any]) -> set[str]:
    return {f["code"] for fl in report_json["files"] for f in fl["findings"]}


def _json(
    kb: Path, capsys: pytest.CaptureFixture[str], *targets: Path
) -> tuple[int, dict[str, Any]]:
    rc, out, _ = _run(kb, capsys, *targets, json_mode=True)
    return rc, json.loads(out)


def test_valid_prose_and_valid_batch_report_no_errors(kb, capsys) -> None:
    prose = _put(kb, f"{GOOD_NAME}.md", _prose())
    batch = _put(kb, "20260806T140212Z-9f3ac1d3.jsonl", _jsonl(_envelope(), _record()))
    rc, report = _json(kb, capsys, prose, batch)
    assert rc == 0
    assert report["summary"]["errors"] == 0
    shapes = {Path(f["path"]).name: f["shape"] for f in report["files"]}
    assert shapes[prose.name] == "prose"
    assert shapes[batch.name] == "corrections-batch"
    assert [f for fl in report["files"] for f in fl["findings"] if f["severity"] == "error"] == []


def test_each_defect_gets_its_own_finding_code(kb, capsys) -> None:
    badname = _put(kb, "notes.md", _prose())
    badver = _put(
        kb,
        "20260806T140213Z-aaaaaaa1.jsonl",
        _jsonl(_envelope(schema_version=S_VERSION), _record()),
    )
    batch = _put(
        kb,
        "20260806T140214Z-aaaaaaa2.jsonl",
        _jsonl(
            _envelope(),
            _record(zzz_unknown=S_VALUE),
            _record(target=S_HANDLE),
            _record(op="upsert"),
            _record(field=S_FIELD),
            _record(target={"type": S_TYPE, "handle": {"emails": S_HANDLE}}),
        ),
    )
    rc, report = _json(kb, capsys, badname, badver, batch)
    assert rc == 1
    by_file = {Path(f["path"]).name: f for f in report["files"]}
    assert "filename-nonconforming" in _codes({"files": [by_file[badname.name]]})
    ver = by_file[badver.name]
    assert ver["shape"] == "unsupported-version"
    assert [(f["code"], f["severity"]) for f in ver["findings"] if f["severity"] == "error"] == [
        ("unsupported-version", "error")
    ]
    found = {(f["code"], f["record"]) for f in by_file[batch.name]["findings"]}
    assert ("record-unknown-key", 0) in found
    assert ("record-target-invalid", 1) in found
    assert ("record-op-invalid", 2) in found
    assert ("field-not-allowlisted", 3) in found
    assert ("type-undeclared", 4) in found
    unknown = [f for f in by_file[batch.name]["findings"] if f["code"] == "record-unknown-key"]
    assert unknown[0]["key"] == "zzz_unknown"


def test_wrong_correction_id_is_processed_under_the_engine_id_and_noted(
    kb, capsys, content_reader, store
) -> None:
    wiki = kb / "wiki"
    (wiki / "p.md").write_text("---\nuid: person-a\ntype: person\nname: A\n---\nBody.\n")
    config = load_config(kb)
    envelope = parse_batch_envelope(_jsonl(_envelope(submitter="delivery-monitor")))
    assert envelope is not None
    rec = _record(
        target={"uid": "person-a"},
        value="VP Engineering",
        source="api:enrichment-vendor",
        correction_id=S_ID,
    )
    result = process_correction_record(
        rec,
        envelope,
        index=wiki_index(wiki, reader=content_reader),
        store=store,
        registry_entities={},
        config=config,
    )
    expected = compute_correction_id(
        schema_version=1,
        target={"uid": "person-a"},
        op="set",
        field_name="current_title",
        value="VP Engineering",
    )
    assert result.disposition == "applied"
    assert result.correction_id == expected != S_ID

    batch = _put(kb, "20260806T140215Z-aaaaaaa3.jsonl", _jsonl(_envelope(), rec))
    rc, report = _json(kb, capsys, batch)
    notes = [f for f in report["files"][0]["findings"] if f["code"] == "correction-id-ignored"]
    assert len(notes) == 1 and notes[0]["severity"] == "note"
    assert rc == 0


def test_shape_verdict_equals_what_the_compile_run_does(
    kb, capsys, content_reader, store
) -> None:
    files = {
        "20260806T140211Z-9f3ac1d2.md": _prose(),
        "plain.md": _prose(),
        "20260806T140212Z-9f3ac1d3.jsonl": _jsonl(_envelope(), _record()),
        "badver.jsonl": _jsonl(_envelope(schema_version=S_VERSION), _record()),
        "nobatchid.jsonl": _jsonl(_envelope(batch_id=""), _record()),
        "records.jsonl": _jsonl({"a": 1}, {"b": 2}),
        "empty.jsonl": "",
        "garbage.jsonl": "not json at all\n",
        "data.txt": "ignored by discovery\n",
    }
    paths = [_put(kb, name, text) for name, text in files.items()]
    set_aside: list[str] = []
    seen_as_prose = {
        rf.path.name
        for rf in discover_raw_files(
            store, load_config(kb), reader=content_reader, unsupported=set_aside
        )
    }
    set_aside_names = {ref.rsplit("/", 1)[-1] for ref in set_aside}
    batches = {p.name for p, _src, _env in find_correction_batches(store)}
    rc, report = _json(kb, capsys, *paths)
    assert rc == 1  # badver was set aside, nobatchid fell through
    for entry in report["files"]:
        name = Path(entry["path"]).name
        if name in batches:
            expected = "corrections-batch"
        elif name in set_aside_names:
            expected = "unsupported-version"
        elif name in seen_as_prose:
            expected = "prose"
        else:
            expected = "not-seen"
        assert entry["shape"] == expected, name
    shapes = {Path(e["path"]).name: e["shape"] for e in report["files"]}
    assert shapes["data.txt"] == "not-seen"
    assert shapes["badver.jsonl"] == "unsupported-version"
    assert shapes["nobatchid.jsonl"] == "prose"
    fell = {
        Path(e["path"]).name
        for e in report["files"]
        if any(f["severity"] == "error" for f in e["findings"])
    }
    assert fell == {"badver.jsonl", "nobatchid.jsonl"}


def test_directory_argument_checks_the_files_in_it(kb, capsys) -> None:
    _put(kb, f"{GOOD_NAME}.md", _prose())
    (kb / "raw" / "feed" / "sub").mkdir()
    (kb / "raw" / "feed" / "sub" / "x.txt").write_text("x")
    rc, report = _json(kb, capsys, kb / "raw" / "feed")
    names = {Path(f["path"]).name: f["shape"] for f in report["files"]}
    assert names == {f"{GOOD_NAME}.md": "prose", "x.txt": "not-seen"}
    assert rc == 0


def test_prose_warnings(kb, capsys) -> None:
    nosource = _put(kb, f"{GOOD_NAME}.md", _prose(source=None))
    badtype = _put(kb, "20260806T140216Z-aaaaaaa4.md", _prose(type=S_TYPE))
    rc, report = _json(kb, capsys, nosource, badtype)
    assert rc == 0
    assert _codes(report) == {"prose-source-missing", "type-undeclared"}


@pytest.mark.parametrize("json_mode", [False, True])
def test_no_fixture_value_appears_in_output(kb, capsys, json_mode) -> None:
    paths = [
        _put(kb, "20260806T140217Z-aaaaaaa5.md", _prose(type=S_TYPE)),
        _put(
            kb,
            "20260806T140218Z-aaaaaaa6.jsonl",
            _jsonl(
                _envelope(),
                _record(correction_id=S_ID),
                _record(field=S_FIELD, op=S_VALUE),
                _record(target={"type": S_TYPE, "handle": {"emails": S_HANDLE}}),
                _record(target=S_HANDLE),
            ),
        ),
        _put(
            kb,
            "20260806T140219Z-aaaaaaa7.jsonl",
            _jsonl(_envelope(schema_version=S_VERSION), _record()),
        ),
    ]
    rc, out, err = _run(kb, capsys, *paths, json_mode=json_mode)
    assert rc == 1
    assert out
    for s in SENTINELS:
        assert s not in out and s not in err, s


def test_json_output_validates_against_committed_schema(kb, capsys) -> None:
    ok = _put(kb, f"{GOOD_NAME}.md", _prose())
    bad = _put(
        kb, "20260806T140220Z-aaaaaaa8.jsonl", _jsonl(_envelope(schema_version=7), _record())
    )
    txt = _put(kb, "x.txt", "x")
    rc, report = _json(kb, capsys, ok, bad, txt)
    jsonschema.validate(report, SCHEMA)
    assert report["contract"] == {"prose": [1], "corrections": sorted(KNOWN_SCHEMA_VERSIONS)}
    assert rc == 1


def test_exit_two_when_it_cannot_run(tmp_path, kb, capsys) -> None:
    f = _put(kb, f"{GOOD_NAME}.md", _prose())
    rc, out, err = _run(tmp_path / "absent", capsys, f)
    assert (rc, out) == (2, "")
    assert err
    rc, _, err = _run(kb, capsys, kb / "raw" / "feed" / "missing.md")
    assert rc == 2 and err
    (kb / "athenaeum.yaml").write_text(
        "recall:\n  extra_intake_roots: [/nonexistent-sentinel-root]\n"
    )
    rc, _, err = _run(kb, capsys, f)
    assert rc == 2 and "nonexistent-sentinel-root" not in err


def test_writes_nothing(kb, capsys) -> None:
    _put(kb, f"{GOOD_NAME}.md", _prose())
    _put(kb, "20260806T140212Z-9f3ac1d3.jsonl", _jsonl(_envelope(), _record(correction_id=S_ID)))

    def snapshot() -> dict[str, tuple[int, bytes]]:
        return {
            str(p.relative_to(kb)): (p.stat().st_mtime_ns, p.read_bytes())
            for p in sorted(kb.rglob("*"))
            if p.is_file()
        }

    before = snapshot()
    _run(kb, capsys, kb / "raw" / "feed")
    assert snapshot() == before


def test_contract_reads_versions_from_one_place() -> None:
    assert intake_check.contract() == {
        "prose": list(intake_check.PROSE_FORMAT_VERSIONS),
        "corrections": sorted(KNOWN_SCHEMA_VERSIONS),
    }


def _batch_codes(kb, capsys, *records: Any, envelope: dict[str, Any] | None = None):
    batch = _put(
        kb,
        "20260806T140215Z-aaaaaaa3.jsonl",
        _jsonl(envelope or _envelope(), *records),
    )
    rc, report = _json(kb, capsys, batch)
    found = {(f["code"], f["record"], f["key"]) for f in report["files"][0]["findings"]}
    return rc, found


def _without(rec: dict[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in rec.items() if k != key}


def test_missing_value_is_flagged(kb, capsys) -> None:
    rc, found = _batch_codes(kb, capsys, _without(_record(), "value"))
    assert rc == 1
    assert ("record-missing-value", 0, "value") in found


@pytest.mark.parametrize("bad", [None, "", "   ", 12])
def test_observed_at_missing_or_empty_is_flagged(kb, capsys, bad) -> None:
    rc, found = _batch_codes(
        kb, capsys, _record(observed_at=bad), _without(_record(), "observed_at")
    )
    assert rc == 1
    assert ("record-observed-at-invalid", 0, "observed_at") in found
    assert ("record-observed-at-invalid", 1, "observed_at") in found


def test_source_missing_and_unparseable_are_flagged(kb, capsys) -> None:
    rc, found = _batch_codes(
        kb, capsys, _without(_record(), "source"), _record(source={"nope": 1}), _record(source=7)
    )
    assert rc == 1
    assert ("record-source-missing", 0, "source") in found
    invalid = {r for c, r, _ in found if c == "record-source-invalid"}
    # whatever parse_source refuses, the checker flags: same function as the applier
    from athenaeum.corrections import parse_source

    for ordinal, bad in ((1, {"nope": 1}), (2, 7)):
        try:
            parse_source(bad)
            refused = False
        except ValueError:
            refused = True
        assert (ordinal in invalid) == refused


def test_envelope_defaults_satisfy_source_and_observed_at(kb, capsys) -> None:
    rec = {
        k: v for k, v in _record().items() if k not in ("source", "observed_at")
    }
    env = _envelope(
        defaults={"source": S_SOURCE, "observed_at": "2026-08-06T05:58:40Z"}
    )
    rc, found = _batch_codes(kb, capsys, rec, envelope=env)
    assert rc == 0, found


def test_field_name_is_looked_up_unstripped_like_the_processor(kb, capsys) -> None:
    rc, found = _batch_codes(kb, capsys, _record(field=" current_title "), _record(field=""))
    assert rc == 1
    assert ("field-not-allowlisted", 0, "field") in found
    assert ("record-field-invalid", 1, "field") in found


def test_writer_and_op_shape_are_flagged(kb, capsys) -> None:
    rc, found = _batch_codes(kb, capsys, _record(op="add"))
    assert rc == 1
    assert ("record-op-shape-mismatch", 0, "op") in found
    rc, found = _batch_codes(kb, capsys, _record(), envelope=_envelope(submitter="someone-else"))
    assert rc == 1
    assert ("field-writer-not-permitted", 0, "submitter") in found


def test_new_codes_never_print_values(kb, capsys) -> None:
    _batch_codes(kb, capsys, _without(_record(), "value"), _record(observed_at=""))
    batch = kb / "raw" / "feed" / "20260806T140215Z-aaaaaaa3.jsonl"
    rc, out, err = _run(kb, capsys, batch)
    assert rc == 1
    for sentinel in SENTINELS:
        assert sentinel not in out + err


def test_record_flagged_exactly_when_the_processor_raises_it(kb, capsys) -> None:
    """A record the checker passes clean is not raised for shape by the applier."""
    from athenaeum.corrections import hoist_record, record_shape_problems

    good = _record()
    assert record_shape_problems(good, hoist_record(good, {})) == []
    bad = _without(good, "value")
    assert [c for c, _ in record_shape_problems(bad, hoist_record(bad, {}))] == ["value"]


def test_local_refusal_exits_two(kb, capsys, monkeypatch) -> None:
    from athenaeum.storage import local

    def boom(*_a: Any, **_k: Any) -> None:
        raise local.LocalRefusal("refused")

    monkeypatch.setattr(intake_check, "check_paths", boom)
    f = _put(kb, f"{GOOD_NAME}.md", _prose())
    rc, out, err = _run(kb, capsys, f)
    assert (rc, out) == (2, "")
    assert "LocalRefusal" in err


def test_non_batch_jsonl_with_schema_version_is_prose_not_unsupported(kb, capsys) -> None:
    f = _put(
        kb,
        "20260806T140216Z-aaaaaaa4.jsonl",
        json.dumps({"schema_version": S_VERSION, "event": "x"}) + "\n",
    )
    rc, report = _json(kb, capsys, f)
    assert report["files"][0]["shape"] == "prose"
    assert "unsupported-version" not in _codes(report)
