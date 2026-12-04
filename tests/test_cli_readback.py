# SPDX-License-Identifier: Apache-2.0
"""Producer read-back through the CLI (athenaeum#3317).

A producer asks "is there already a page for this address or handle?" and
searches by text without opening any file under the wiki directory:

* ``recall <handle>`` -- one JSON document (the handle path, unchanged here).
* ``recall <text> --json`` -- a JSON array, one object per hit.
* the default tab-separated form of ``recall <text>`` -- byte-identical.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
import yaml

from athenaeum import pii
from athenaeum._cmd_query import cmd_recall
from athenaeum.search import get_backend
from athenaeum.storage import load_config, resolve_indexed_surfaces

# The default output for the fixture query below, captured from the code as it
# stood before ``--json`` existed. Tabs are literal.
_BASELINE_TAB_OUTPUT = (
    "-0.00\talex.md\tAlex Widget calibrates zephyr gauges.\n"
    "-0.00\tauto-memory/mem.md\t[uncompiled] Raw zephyr memory intake.\n"
    "-0.00\tloose.md\tA loose zephyr note without any uid.\n"
)

_PRIVATE_EMAIL = "sam@example.org"

# Contact values live off-corpus on this deployment shape; a handle query is
# answered by exact reverse lookup against that store.
_STORAGE_CONFIG: dict[str, object] = {
    "storage": {
        "mapping": {"pii": "excluded"},
        "routes": [
            {
                "page_type": "person",
                "fields": ["emails", "phones", "former_emails", "alt_emails"],
                "to": ["excluded"],
            }
        ],
    }
}


def _write_contact(k: Path, filename: str, uid: str, email: str) -> None:
    root = pii.contacts_surface_root(k, _STORAGE_CONFIG)
    root.mkdir(parents=True, exist_ok=True)
    (root / filename).write_text(
        f"---\nuid: {uid}\npii: true\nemails:\n  - {email}\n---\n\nArchival data.\n",
        encoding="utf-8",
    )


@pytest.fixture
def knowledge(tmp_path: Path) -> Path:
    k = tmp_path / "knowledge"
    wiki = k / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "alex.md").write_text(
        "---\nuid: alex\nname: Alex Widget\ntype: person\n---\n\n"
        "Alex Widget calibrates zephyr gauges.\n",
        encoding="utf-8",
    )
    (wiki / "loose.md").write_text(
        "---\nname: Loose Note\ntype: note\n---\n\nA loose zephyr note without any uid.\n",
        encoding="utf-8",
    )
    (wiki / "sam.md").write_text(
        "---\nuid: sam\nname: Sam Widget\ntype: person\naccess: [staff]\n---\n\n"
        f"Sam Widget, reachable at {_PRIVATE_EMAIL}, tunes vortex valves.\n",
        encoding="utf-8",
    )
    (k / "athenaeum.yaml").write_text(yaml.safe_dump(_STORAGE_CONFIG), encoding="utf-8")
    _write_contact(k, "sam-contact.md", "sam", _PRIVATE_EMAIL)
    intake = k / "raw" / "auto-memory"
    intake.mkdir(parents=True)
    (intake / "mem.md").write_text("---\nname: Mem\n---\n\nRaw zephyr memory intake.\n", "utf-8")
    cfg = load_config(k)
    get_backend("fts5").build_index(
        wiki, k / ".cache", indexed_roots=resolve_indexed_surfaces(k, cfg), config=cfg
    )
    return k


def _args(knowledge: Path, query: str, **kw: object) -> argparse.Namespace:
    return argparse.Namespace(
        path=knowledge,
        query=query,
        top_k=5,
        cache_dir=knowledge / ".cache",
        backend="fts5",
        audience=kw.get("audience"),
        as_of=None,
        include_sensitive=False,
        usage_class=[],
        type_filter=[],
        json=kw.get("json", False),
    )


def _run(
    knowledge: Path, query: str, capsys: pytest.CaptureFixture[str], **kw: object
) -> tuple[int, str, str]:
    rc = cmd_recall(_args(knowledge, query, **kw))
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


class TestTabSeparatedOutputUnchanged:
    def test_default_output_is_byte_identical_to_the_pre_json_baseline(
        self, knowledge: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, out, _ = _run(knowledge, "zephyr", capsys)
        assert rc == 0
        assert out == _BASELINE_TAB_OUTPUT


class TestRecallJson:
    def test_json_carries_every_tab_hit_with_same_score_filename_preview(
        self, knowledge: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, tab_out, _ = _run(knowledge, "zephyr", capsys)
        rc, json_out, _ = _run(knowledge, "zephyr", capsys, json=True)
        hits = json.loads(json_out)
        assert rc == 0
        tab_rows = [line.split("\t") for line in tab_out.splitlines()]
        assert [(f"{h['score']:.2f}", h["filename"], h["preview"]) for h in hits] == [
            (s, f, p) for s, f, p in tab_rows
        ]

    def test_json_carries_uid_type_and_uncompiled(
        self, knowledge: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, out, _ = _run(knowledge, "zephyr", capsys, json=True)
        by_name = {h["filename"]: h for h in json.loads(out)}
        assert set(by_name["alex.md"]) == {
            "score",
            "filename",
            "preview",
            "uid",
            "type",
            "uncompiled",
        }
        assert by_name["alex.md"]["uid"] == "alex"
        assert by_name["alex.md"]["type"] == "person"
        assert by_name["alex.md"]["uncompiled"] is False
        assert by_name["loose.md"]["uid"] is None
        assert by_name["loose.md"]["type"] == "note"
        assert by_name["auto-memory/mem.md"]["uid"] is None
        assert by_name["auto-memory/mem.md"]["uncompiled"] is True

    def test_no_hits_is_an_empty_array(
        self, knowledge: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, out, _ = _run(knowledge, "nonexistentterm", capsys, json=True)
        assert rc == 0
        assert json.loads(out) == []

    def test_restricted_audience_json_omits_unreadable_pages_and_stdout_stays_json(
        self, knowledge: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, open_out, _ = _run(knowledge, "vortex", capsys, json=True)
        assert [h["uid"] for h in json.loads(open_out)] == ["sam"]
        _, out, err = _run(knowledge, "vortex", capsys, json=True, audience="outsider")
        assert json.loads(out) == []
        assert "sam" not in out
        assert err.startswith("No results")


class TestHandlePathKeysArePinned:
    def test_resolved_handle_keys_a_producer_relies_on(
        self, knowledge: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        for flag in (False, True):
            rc, out, _ = _run(knowledge, _PRIVATE_EMAIL, capsys, json=flag)
            doc = json.loads(out)
            assert rc == 0
            assert {"resolved", "reason", "uid", "candidate_uids"} <= set(doc)
            assert doc["resolved"] is True
            assert doc["uid"] == "sam"
            assert doc["reason"] is None
            assert doc["candidate_uids"] == []

    def test_ambiguous_handle_reports_every_candidate_uid(
        self, knowledge: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (knowledge / "wiki" / "sam-two.md").write_text(
            "---\nuid: sam-two\nname: Sam Two\ntype: person\n---\n\nAnother Sam.\n",
            encoding="utf-8",
        )
        _write_contact(knowledge, "sam-two-contact.md", "sam-two", _PRIVATE_EMAIL)
        _, out, _ = _run(knowledge, _PRIVATE_EMAIL, capsys)
        doc = json.loads(out)
        assert doc["resolved"] is False
        assert doc["reason"] == "ambiguous"
        assert doc["candidate_uids"] == ["sam", "sam-two"]

    def test_audience_that_cannot_read_the_page_gets_no_match(
        self, knowledge: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, out, _ = _run(knowledge, _PRIVATE_EMAIL, capsys, audience="outsider")
        doc = json.loads(out)
        assert doc["resolved"] is False
        assert doc["reason"] == "no-match"
        assert doc["uid"] is None
        assert doc["candidate_uids"] == []
