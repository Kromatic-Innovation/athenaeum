# SPDX-License-Identifier: Apache-2.0
"""A raw file that stays in ``raw/`` because it is stricter is shown by ``recall`` and the
listing of entities only to a caller who may read the private location (athenaeum#4490)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from athenaeum.stuck_ledger import start_private_list
from tests.test_mcp_oauth_resource_server import ISSUER
from tests.test_page_rules_served import (
    ALLOWED_SUBJECT,
    OTHER_SUBJECT,
    SERVICE_SUBJECT,
    THERE,
    _mark,
    _mcp_client,
    _raw,
    _raw_questions,
    _same,
    _serve_and_call,
    _served,
    _text,
)
from tests.test_page_rules_served import _fresh_rights as _fresh_rights
from tests.test_page_rules_served import issuer as issuer

LABELS = {
    "order": ["open", "internal", "confidential", "personal"],
    "unlabelled": "internal",
    "private_part": {"store": "private"},
}
WAITING = "claude-session/20260101T000001Z-bbbbbbbb.md"
#: One file for each way a note stays in ``raw/``.
KEPT = {
    "auto-memory/scope/feedback_stricter.md": "type: feedback\naccess: confidential",
    "auto-memory/scope/feedback_unreadable.md": "type: feedback\naccess: open\naccess: personal",
    # Past any byte limit a test sets and past what is read at first.
    "claude-session/20260101T000000Z-aaaaaaaa.md": f"note: {'x ' * 40000}\naccess: confidential",
    # Listable entities: one that only waits, and one that is stricter.
    WAITING: "uid: wait0001\ntype: person\nname: Wanda Waiting\naccess: internal",
    "claude-session/20260101T000004Z-eeeeeeee.md": (
        "uid: stri0001\ntype: person\nname: Stella Stricter\naccess: confidential"
    ),
}
OPEN = {
    "auto-memory/scope/feedback_open.md": "name: Kettle three\ntype: feedback",
    "claude-session/20260101T000002Z-cccccccc.md": "source: x",
    "claude-session/20260101T000003Z-dddddddd.md": (
        "uid: open0001\ntype: person\nname: Olga Open\naccess: internal"
    ),
}


@pytest.mark.parametrize("backend", ["keyword", "fts5"])
def test_a_stricter_raw_file_is_shown_only_with_the_right(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, issuer: Any, backend: str
) -> None:
    """To a signed-in caller without it every reply is the one of a store without the file."""
    replies: dict[str, dict[str, list[str]]] = {}
    for name, files in (("with", {**OPEN, **KEPT}), ("without", OPEN)):
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / name / "cache"))
        root = _served(tmp_path / name, "others-named")
        cfg = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
        cfg["search_backend"] = backend
        cfg["privacy"] = {"labels": LABELS}
        cfg["access"]["grants"].append({"to": "person:other", "rights": ["read"], "on": "own"})
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
        reader = {"rights": ["read"], "members": [{"iss": ISSUER, "sub": OTHER_SUBJECT}]}
        declared = {"version": 1, "store_id": "st_q7m2xk4vwz5e", "roles": {"reader": reader}}
        (root / "private" / "_store").mkdir()
        (root / "private" / "_store" / "access.yaml").write_text(yaml.safe_dump(declared), "utf-8")
        _raw(root, files)
        waiting = {"last_error": "NotPlacedError", "hash": "0", "failures": 0, "waits": 1}
        stuck = json.dumps({"files": {WAITING: waiting}})
        (root / "wiki" / "_stuck_files.json").write_text(stuck, encoding="utf-8")
        # A run made this machine's own list; without it no note is shown to the others.
        start_private_list(SimpleNamespace(directory=lambda *_a, at=root, **_k: at / "wiki"))
        if backend != "keyword":
            index = ["--path", str(root), "--cache-dir", str(root.parent / "cache")]
            subprocess.run([sys.executable, "-m", "athenaeum.cli", "reindex", *index], check=True)
        got: dict[str, list[str]] = {}

        def calls(server: Any, got: dict[str, list[str]] = got) -> str:
            app = server.http_app(path="/mcp")

            async def go() -> None:
                async with app.router.lifespan_context(app):
                    for subject in (ALLOWED_SUBJECT, SERVICE_SUBJECT, OTHER_SUBJECT):
                        async with _mcp_client(app, issuer.mint(sub=subject)) as client:
                            for tool, given in _raw_questions():
                                reply = await client.call_tool(tool, given, raise_on_error=False)
                                got.setdefault(subject, []).append(_same(_text(reply), THERE))

            asyncio.run(go())
            return ""

        key = {"jwks_http_client": issuer.http_client()}
        with monkeypatch.context() as patched:
            _serve_and_call(patched, root, calls, "--transport", "http", **key)
        replies[name] = got
    for subject in (ALLOWED_SUBJECT, SERVICE_SUBJECT):
        assert replies["with"][subject] == replies["without"][subject]
    shut, open_ = ("".join(replies["with"][who]) for who in (ALLOWED_SUBJECT, OTHER_SUBJECT))
    assert not [name for name in KEPT if _mark(name) in shut or Path(name).stem in shut]
    for name in ('"Wanda Waiting"', '"Stella Stricter"'):  # as the listing names them
        assert name not in shut and name in open_
    assert '"Olga Open"' in shut
    if backend == "fts5":  # the other engine searches the wiki, and here finds names only
        assert not [name for name in OPEN if _mark(name) not in shut]
        assert not [name for name in KEPT if _mark(name) not in open_]
