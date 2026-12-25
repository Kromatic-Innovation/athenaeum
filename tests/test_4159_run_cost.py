# SPDX-License-Identifier: Apache-2.0
"""Per-decision and per-create costs of a librarian run (athenaeum#4159).

Two costs are pinned here. The create-name gate must not embed every existing page
name when no confirmer is wired, because the answer is then always "no match". And
an unwritable access-decision log must cost a bounded read per decision and must not
write one warning per decision.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum.access import audit, authorization
from athenaeum.models import ClassifiedEntity
from athenaeum.request_context import RequestContext
from athenaeum.storage import DEFAULT_ADAPTER_NAME, local
from athenaeum.tiers import gate_create_name_classifications
from tests.store_support import wiki_index


def _person(name: str) -> ClassifiedEntity:
    return ClassifiedEntity(
        name=name,
        entity_type="person",
        tags=[],
        access="internal",
        is_new=True,
        existing_uid=None,
        observations="o",
    )


@pytest.mark.parametrize(("with_client", "embed_calls"), [(False, 0), (True, 2)])
def test_the_gate_embeds_page_names_only_when_a_match_could_be_confirmed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content_reader: Any,
    with_client: bool,
    embed_calls: int,
) -> None:
    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "a.md").write_text(
        "---\nuid: aaaaaaaa\nname: Ada Example\ntype: person\n---\n\nBody.\n",
        encoding="utf-8",
    )
    calls: list[int] = []

    def embed(texts: list[str]) -> list[list[float]]:
        calls.append(len(texts))
        return [[1.0, 0.0]] + [[0.0, 1.0] for _ in texts[1:]]

    monkeypatch.setattr("athenaeum.entity_resolution.embed_texts", embed)

    outcome = gate_create_name_classifications(
        [_person("Zed Quillfeather"), _person("Mara Oakenshaw")],
        "raw/x.md",
        "content",
        {},
        index=wiki_index(wiki, reader=content_reader),
        client=MagicMock() if with_client else None,
    )

    assert [c.name for c in outcome.kept] == ["Zed Quillfeather", "Mara Oakenshaw"]
    assert len(calls) == embed_calls


# -- the unwritable decision log ---------------------------------------------


def _append(cache: Path) -> dict[str, Any]:
    return audit.append_decision(
        right="read", outcome="granted", reason="granted", cache_dir=cache
    )


def _wedged_log(cache: Path, rows: int) -> None:
    """A log whose head record does not match its newest row: "the tail was changed".

    Two unrecorded appends no longer refuse (athenaeum#4160); a changed tail still does.
    """
    written = [_append(cache) for _ in range(rows)]
    local.state("access_decision_head", cache_dir=cache, key="main").put(
        {"seq": written[-1]["seq"], "hash": "1" * 64}, expect=local.ANY
    )


@pytest.mark.parametrize("rows", [5, 600])
def test_a_refused_append_parses_one_row_however_long_the_log_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: int
) -> None:
    _wedged_log(tmp_path, rows)
    parsed: list[bytes] = []
    real_row = local._tolerant_row

    def counting_row(line: bytes) -> dict[str, Any] | None:
        parsed.append(line)
        return real_row(line)

    def whole_read(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the whole log was read")

    monkeypatch.setattr(local, "_tolerant_row", counting_row)
    monkeypatch.setattr(local.Ledger, "read", whole_read)
    monkeypatch.setattr(local.Ledger, "read_all", whole_read)

    with pytest.raises(audit.AuditUnwritable, match="the tail was changed"):
        _append(tmp_path)

    # the last line is empty (the file ends in a newline), then the newest row
    assert len([line for line in parsed if line]) == 1


def test_a_refused_unsealed_stretch_is_walked_once_across_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refused state that costs a walk: two or more rows past the head, broken."""
    written = [_append(tmp_path) for _ in range(600)]
    local.state("access_decision_head", cache_dir=tmp_path, key="main").put(
        {"seq": 2, "hash": audit._hash(written[1])}, expect=local.ANY
    )
    path = tmp_path / "access-decisions" / "main.jsonl"
    lines = path.read_text().splitlines()
    lines[5] = lines[5].replace('"granted"', '"grantex"', 1)
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(audit.AuditUnwritable, match="does not chain"):
        _append(tmp_path)

    read: list[bytes] = []
    original = local.Ledger.iter_lines_reversed

    def counting(self: Any, **kw: Any) -> Any:
        for line in original(self, **kw):
            read.extend([line] if line else [])
            yield line

    monkeypatch.setattr(local.Ledger, "iter_lines_reversed", counting)
    for _ in range(3):
        audit._UNCHAINED.clear()  # as a new process starts
        audit._CURSORS.clear()
        with pytest.raises(audit.AuditUnwritable, match="does not chain"):
            _append(tmp_path)
    assert len(read) == 3  # one tail row per refusal, never the stretch


def _authorizer(cache: Path, *, access_block: bool) -> authorization.AccessAuthorizer:
    config = (
        {"access": {"operator": "person:op", "stores": {}, "grants": []}}
        if access_block
        else {}
    )
    return authorization.AccessAuthorizer(config, cache, cache_dir=cache)


def test_an_unwritable_log_warns_once_and_then_reports_the_count(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _wedged_log(tmp_path, 5)
    authz = _authorizer(tmp_path, access_block=False)
    assert authz.single_user
    before = (tmp_path / "access-decisions" / "main.jsonl").read_bytes()

    with caplog.at_level("WARNING", logger=authorization.__name__):
        # ``delete`` is a write, so a single-user install tries to log it.
        answers = [
            authz.check(RequestContext.system("cli"), "delete", DEFAULT_ADAPTER_NAME).allowed
            for _ in range(1000)
        ]
        unknown = authz.check(RequestContext.system("nobody"), "delete", DEFAULT_ADAPTER_NAME)
        first = [r.getMessage() for r in caplog.records]
        authorization._report_unlogged()

    assert answers == [True] * 1000  # today's answer stands
    assert not unknown.allowed  # and so does today's refusal
    assert len(first) == 1 and "the tail was changed" in first[0]
    assert "athenaeum access log verify" in first[0]
    assert "1001 access decisions were not logged" in caplog.records[-1].getMessage()
    assert len(caplog.records) == 2
    assert (tmp_path / "access-decisions" / "main.jsonl").read_bytes() == before


def test_a_healthy_log_appends_every_decision_and_verifies(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    authz = _authorizer(tmp_path, access_block=False)
    with caplog.at_level(logging.WARNING, logger=authorization.__name__):
        for _ in range(5):
            assert authz.check(RequestContext.system("cli"), "delete", DEFAULT_ADAPTER_NAME).allowed
    result = audit.verify_chain(cache_dir=tmp_path)
    assert (result.ok, result.rows) == (True, 5)
    assert not caplog.records
