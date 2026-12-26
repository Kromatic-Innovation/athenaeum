# SPDX-License-Identifier: Apache-2.0
"""Both transports run the same Tier 0 steps, with no model call (athenaeum#4298)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import librarian, search
from athenaeum.librarian import run
from athenaeum.storage import ReadOnlySurfaceError
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _seed_root,
    _store_over,
)

_STAMP = "observed_at: 2026-08-25\nsource: script:example-relay"
_NOTES = [
    # A source handle for a page that exists.
    "---\nuid: zq000001\ntype: company\nname: Thornhollow\n"
    "linkedin_url: https://www.linkedin.com/company/thornhollow-example\n---\n",
    # A verified bounce verdict that is not an RFC code.
    f"---\nuid: zq000002\n{_STAMP}\n---\n\nEmail bounce observed: one@example.com — hard "
    "bounce on 2026-08-25.\n\nDelivery diagnostic, verbatim: 550 user unknown\n",
    # An opt-out.
    "---\nuid: zq000003\n---\n\nDo not email two@example.com. Reported by an operator.\n",
    # A hard bounce, for the contacts surface.
    f"---\n{_STAMP}\n---\n\nThe address three@example.org hard-bounced. "
    "Diagnostic: 550 5.1.1 user unknown.\n",
]
_PAGES = {"zq000001": "Thornhollow", "zq000002": "Vantor Mills", "zq000003": "Okonvar Press"}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr(search, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(search, "_EF_LOADED", True)


def _run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> tuple[Path, list[str]]:
    base = tmp_path / ("batch" if batch else "live")
    base.mkdir()
    root = _seed_root(base, "kb", _NOTES)
    for uid, name in _PAGES.items():
        (root / "wiki" / f"{uid}-{name.split()[0].lower()}.md").write_text(
            f"---\nuid: {uid}\ntype: company\nname: {name}\naccess: internal\n"
            f"created: '2026-08-20'\nupdated: '2026-08-20'\n---\n\n# {name}\n\nBody.\n"
        )
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "pages"], cwd=root, check=True)
    asked: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        asked.append(params["messages"][0]["content"])
        return "[]"

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    store = _store_over(root)
    assert run(raw_store=store, wiki_store=store, store=store, batch_mode=batch) == 0
    return root, asked


def _stored(root: Path) -> dict[str, str]:
    """Every page, raw file and contact record the run leaves, by path."""
    return {
        str(path.relative_to(root)): path.read_text()
        for path in sorted(root.rglob("*.md"))
        if ".git" not in path.parts and not path.name.startswith("_")
    }


def test_both_transports_leave_the_same_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, live_asked = _run(tmp_path, monkeypatch, False)
    batched, batch_asked = _run(tmp_path, monkeypatch, True)

    assert not live_asked and not batch_asked
    stored = _stored(batched)
    assert stored == _stored(live)
    everything = "\n".join(stored.values())
    for mark in ("thornhollow-example", "bounced:", "do_not_email: true", "three@example.org"):
        assert mark in everything
    assert not list((batched / "raw").rglob("*.md"))


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_read_only_surface_keeps_the_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise ReadOnlySurfaceError("read-only surface")

    monkeypatch.setattr(librarian, "tier0_handle_upsert", refuse)

    root, asked = _run(tmp_path, monkeypatch, batch)

    assert not asked
    assert len(list((root / "raw").rglob("*.md"))) == len(_NOTES)
