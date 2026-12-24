# SPDX-License-Identifier: Apache-2.0
"""Per-decision and per-create costs of a librarian run (athenaeum#4159).

Two costs are pinned here. The create-name gate must not embed every existing page
name when no confirmer is wired, because the answer is then always "no match". And
an unwritable access-decision log must cost a bounded read per decision and must not
write one warning per decision.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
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


@pytest.fixture(autouse=True)
def _fresh_counts() -> Iterator[None]:
    authorization._UNLOGGED.clear()
    yield
    authorization._UNLOGGED.clear()


def _append(cache: Path) -> dict[str, Any]:
    return audit.append_decision(
        right="read", outcome="granted", reason="granted", cache_dir=cache
    )


def _wedged_log(cache: Path, rows: int) -> None:
    """A log two rows past its head record: "the tail was changed"."""
    written = [_append(cache) for _ in range(rows)]
    head = written[-3]
    local.state("access_decision_head", cache_dir=cache, key="main").put(
        {"seq": head["seq"], "hash": audit._hash(head)}, expect=local.ANY
    )


class _Counting:
    def __init__(self, handle: Any, total: list[int]) -> None:
        self._handle, self._total = handle, total

    def __enter__(self) -> "_Counting":
        return self

    def __exit__(self, *exc: object) -> None:
        self._handle.close()

    def seek(self, *args: int) -> int:
        return int(self._handle.seek(*args))

    def read(self, size: int = -1) -> bytes:
        data: bytes = self._handle.read(size)
        self._total[0] += len(data)
        return data


@pytest.mark.parametrize("rows", [5, 600])
def test_a_refused_append_reads_one_block_however_long_the_log_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: int
) -> None:
    _wedged_log(tmp_path, rows)
    total = [0]
    real_open, real_read_bytes = Path.open, Path.read_bytes

    def counting_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        handle = real_open(self, *args, **kwargs)
        return _Counting(handle, total) if self.name == "main.jsonl" else handle

    def no_whole_read(self: Path) -> bytes:
        assert self.name != "main.jsonl", "the whole log was read"
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "open", counting_open)
    monkeypatch.setattr(Path, "read_bytes", no_whole_read)

    with pytest.raises(audit.AuditUnwritable, match="the tail was changed"):
        _append(tmp_path)

    assert 0 < total[0] <= 65536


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
            for _ in range(25)
        ]
        unknown = authz.check(RequestContext.system("nobody"), "delete", DEFAULT_ADAPTER_NAME)
        first = [r.getMessage() for r in caplog.records]
        authorization._report_unlogged()

    assert answers == [True] * 25  # today's answer stands
    assert not unknown.allowed  # and so does today's refusal
    assert len(first) == 1 and "the tail was changed" in first[0]
    assert "26 access decisions were not logged" in caplog.records[-1].getMessage()
    assert len(caplog.records) == 2
    assert (tmp_path / "access-decisions" / "main.jsonl").read_bytes() == before


def test_a_long_run_repeats_the_warning_at_an_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(authorization, "UNLOGGED_WARNING_EVERY", 10)
    with caplog.at_level("WARNING", logger=authorization.__name__):
        for _ in range(25):
            authorization._warn_unlogged(tmp_path, audit.AuditUnwritable("x"))
    assert len(caplog.records) == 3  # the 1st, the 10th and the 20th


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
