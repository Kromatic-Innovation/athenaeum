# SPDX-License-Identifier: Apache-2.0
"""A note that is tried again adds nothing twice (athenaeum#4562), batch and live.

A note's pages are written one after the other, and its raw file is removed last. What can
fail on the way is made to fail for three runs here, then the fourth run is left alone.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import batch, compile_file, librarian
from athenaeum.librarian import run
from tests.test_batch_mode import (  # noqa: F401 - the fixture is used by name
    DEFAULT_CLASSIFY_MODEL,
    _clean_env,
    _FakeClient,
    _open_stores,
    _patch_uids,
    _scripted_responder,
    _seed_root,
    _store_over,
)

pytest.importorskip("anthropic")

TRANSPORTS = ("batch", "live")
NOTE = "Acme Corp sails. WidgetOne too, bo@moss.example.com too.\n"


class Killed(BaseException):
    """Stands for a process that ends: nothing in the package catches it."""


def _fail(*_args: Any, **_kwargs: Any) -> Any:
    raise OSError("injected")


def _kill(*_args: Any, **_kwargs: Any) -> Any:
    raise Killed


class Corpus:
    """One page, one note that adds to it, makes another and raises a question."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport: str) -> None:
        self.monkeypatch = monkeypatch
        self.transport = transport
        self.root = _seed_root(tmp_path, "root", [NOTE], with_acme=True)
        (self.root / "athenaeum.yaml").write_text(
            "librarian:\n  stuck_file_threshold: 99\n  stuck_file_backoff_base_seconds: 0\n"
        )
        self.page = self.root / "wiki" / "acme1234-acme-corp.md"
        self.queue = self.root / "wiki" / "_pending_questions.md"
        _clean_env(monkeypatch)
        _patch_uids(monkeypatch)
        monkeypatch.setattr(librarian, "NAME_MODEL_WAITS", 0)
        client = _FakeClient(self._say, allow_sync=True)
        monkeypatch.setattr("anthropic.Anthropic", lambda **_kwargs: client)

    @staticmethod
    def _say(params: dict[str, Any]) -> str:
        if params["model"] != DEFAULT_CLASSIFY_MODEL:
            return _scripted_responder(params)
        said = {"tags": [], "access": "internal", "observations": "Sails."}
        return json.dumps(
            [
                {"name": "WidgetOne", "entity_type": "concept", **said},
                {"name": "bo@moss.example.com", "entity_type": "company", **said},
            ]
        )

    @property
    def target(self) -> Any:
        return batch if self.transport == "batch" else compile_file

    def run(self, where: Any = None, name: str = "", instead: Callable[..., Any] = _fail) -> Any:
        """One run, with *name* of the module *where* replaced. Its exit code."""
        with self.monkeypatch.context() as patch:
            hits: list[int] = []
            if where is not None:

                def replaced(*args: Any, **kwargs: Any) -> Any:
                    hits.append(1)
                    return instead(*args, **kwargs)

                patch.setattr(where, name, replaced)
            try:
                code: Any = run(_store_over(self.root), batch_mode=self.transport == "batch")
            except Killed:
                code = "killed"
            assert where is None or hits, f"{name} was not reached"
        return code

    def times_on_page(self) -> int:
        return self.page.read_text().count("Merged note from")

    def new_pages(self) -> list[Path]:
        return sorted((self.root / "wiki").glob("*widgetone*.md"))

    def questions(self) -> int:
        return self.queue.read_text().count("- [ ]") if self.queue.exists() else 0

    def notes(self) -> list[Path]:
        return sorted((self.root / "raw").rglob("*.md"))


@pytest.fixture(params=TRANSPORTS)
def corpus(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Corpus:
    return Corpus(tmp_path, monkeypatch, request.param)


@pytest.mark.parametrize("instead", [_fail, _kill])
@pytest.mark.parametrize("name", ["for_the_public_queue", "tier4_escalate"])
def test_a_question_that_cannot_be_saved_leaves_every_page_alone(
    corpus: Corpus, name: str, instead: Callable[..., Any]
) -> None:
    before = corpus.page.read_bytes()
    for _ in range(3):
        assert corpus.run(corpus.target, name, instead) != 0
        assert corpus.page.read_bytes() == before
        assert not corpus.new_pages()
        assert len(corpus.notes()) == 1

    assert corpus.run() == 0
    assert corpus.times_on_page() == 1
    assert len(corpus.new_pages()) == 1
    assert corpus.questions() == 1
    assert not corpus.notes()


def test_a_question_about_a_page_to_come_says_so() -> None:
    from athenaeum.models import EscalationItem, WikiEntity
    from athenaeum.questions_aside import about_pages_to_come

    made = WikiEntity(uid="u1", type="concept", name="Widget One")
    asked = [
        EscalationItem("s/a.md", name, "ambiguous", "Which one?\n\nThe text.")
        for name in ("widget one", "Acme Corp")
    ]
    first, second = about_pages_to_come(asked, [made])
    assert first.description == (
        "Which one? When this was asked, the page did not exist yet.\n\nThe text."
    )
    assert second == asked[1]
