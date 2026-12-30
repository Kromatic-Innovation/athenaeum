# SPDX-License-Identifier: Apache-2.0
"""Live eval: a person page titled with a first name only (athenaeum#4511).

Each case runs :func:`athenaeum.compile_file.process_one` with the person
registry, as the librarian does, and grades what the page gained. It is an
end-to-end safety check: that the page is left out of the prompt for another
person is asserted offline, in ``tests/test_4511_first_name_mentions.py``.

Marker: ``pytest.mark.eval`` — deselected by default (see pyproject).
"""

from __future__ import annotations

import shutil
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum.compile_file import process_one
from athenaeum.models import RawFile, TokenUsage, parse_frontmatter
from athenaeum.person_registry import PersonRegistry
from tests.evals.harness import (
    EVAL_DATA_ROOT,
    LAYER_FIRST_NAME,
    EvalSession,
    RecordingClient,
    build_live_client,
    live_ready,
)
from tests.evals.test_late_people_eval import score_case
from tests.store_support import wiki_index, wiki_store

pytestmark = pytest.mark.eval

_DATA_ROOT = EVAL_DATA_ROOT / "first_name"
PAGE = "fn-person-quillon.md"
#: This module's own token ceiling, checked when it finishes, so that it does not
#: eat into the shared ``EVAL_TOKEN_CEILING``. Seven runs (one case runs five
#: times), two to four calls each.
FIRST_NAME_TOKEN_CEILING = 80_000


def load_cases() -> list[dict[str, Any]]:
    return list(yaml.safe_load((_DATA_ROOT / "cases.yaml").read_text(encoding="utf-8")))


def _body(path: Path) -> str:
    return parse_frontmatter(path.read_text(encoding="utf-8"))[1].strip()


def run_case(case: dict[str, Any], client: Any, root: Path, reader: Any) -> str:
    """The lines the first-name page gained from the case's note."""
    wiki = root / "wiki"
    shutil.copytree(_DATA_ROOT / "wiki", wiki)
    path = root / "raw" / "sessions" / "20260303T120000Z-a77ac401.md"
    path.parent.mkdir(parents=True)
    path.write_text(case["note"], encoding="utf-8")
    raw = RawFile(
        path=path,
        source="sessions",
        timestamp="20260303T120000Z",
        uuid8="a77ac401",
        _content=case["note"],
        reader=reader,
    )
    before = _body(wiki / PAGE).splitlines()
    process_one(
        raw,
        wiki_index(wiki, reader=reader),
        wiki_store(wiki),
        client,
        valid_types=["person", "company", "project", "concept", "source"],
        valid_tags=["staff", "supplier", "active"],
        valid_access=["open", "internal", "confidential", "personal"],
        usage=TokenUsage(),
        person_registry=PersonRegistry(wiki),
    )
    return "\n".join(line for line in _body(wiki / PAGE).splitlines() if line not in before)


def lost(case: dict[str, Any], root: Path) -> str:
    """Why what the note says about the other person is nowhere, ``""`` if it is not."""
    wanted = case.get("elsewhere")
    if not wanted:
        return ""
    for path in (root / "wiki").glob("*.md"):
        if path.name != PAGE and not path.name.startswith("_"):
            if wanted in path.read_text(encoding="utf-8").casefold():
                return ""
    return f"no other page says {wanted!r}"


def score(case: dict[str, Any], gained: str) -> tuple[bool, str]:
    if case.get("unchanged"):
        return not gained.strip(), "the page changed" if gained.strip() else "ok"
    return score_case(case, {"fn-person-quillon": gained})


@pytest.fixture(scope="module")
def _live_ready() -> None:
    ok, reason = live_ready()
    if not ok:
        pytest.skip(reason)


@pytest.fixture(scope="module")
def spent() -> Iterator[EvalSession]:
    session = EvalSession()
    yield session
    used = session.input_tokens + session.output_tokens
    warnings.warn(f"\n[first-name] module tokens: {used}", stacklevel=1)
    assert used <= FIRST_NAME_TOKEN_CEILING, f"first-name token ceiling exceeded ({used})"


@pytest.mark.parametrize("case", load_cases(), ids=lambda c: c["id"])
def test_first_name_case(
    case: dict[str, Any],
    eval_record: bool,
    eval_session: Any,
    _live_ready: None,
    spent: EvalSession,
    tmp_path: Path,
    content_reader,
) -> None:
    trials = case.get("trials", 1)
    outcomes = [
        _trial(case, number, tmp_path / str(number), eval_record, spent, content_reader)
        for number in range(trials)
    ]
    good = sum(ok for ok, _detail, _gained in outcomes)
    passed = good >= case.get("passes", 1)
    detail = f"{good} of {trials} passed: " + " | ".join(d for _ok, d, _g in outcomes)
    gained = "\n---\n".join(g or "unchanged" for _ok, _d, g in outcomes)

    eval_session.record_case(
        LAYER_FIRST_NAME,
        case["id"],
        expected="unchanged" if case.get("unchanged") else str(case["people"]),
        observed=gained,
        passed=passed,
        detail=detail,
    )
    warnings.warn(f"\n[first-name] {case['id']}: {detail}", stacklevel=1)
    assert passed, f"{detail}; gained={gained!r}"


def _trial(
    case: dict[str, Any],
    number: int,
    root: Path,
    eval_record: bool,
    spent: EvalSession,
    content_reader: Any,
) -> tuple[bool, str, str]:
    """``(passed, why, what the page gained)`` for one run of *case*."""
    client = RecordingClient(build_live_client(), record=eval_record, layer=LAYER_FIRST_NAME)
    create = client.messages.create
    calls: list[str] = []

    def observed(**params: Any) -> Any:
        client.start_case(f"{case['id']}-{number}-{len(calls):02d}")
        try:
            response = create(**params)
        finally:
            client.end_case()
        calls.append(str(params.get("model", "")))
        spent.observe_response(calls[-1], response)
        return response

    client.messages.create = observed  # type: ignore[method-assign]
    gained = run_case(case, client, root, content_reader)
    passed, detail = score(case, gained)
    missing = lost(case, root)
    if missing:
        passed, detail = False, f"{detail}; {missing}"
    return passed, detail, gained
