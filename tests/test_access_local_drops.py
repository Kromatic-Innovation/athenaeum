# SPDX-License-Identifier: Apache-2.0
"""Local work under a policy with more than one principal (athenaeum#3293).

A file another program drops under ``raw/`` belongs to whoever ``access: drops:``
names; one nobody is named for is left alone and never ends a run; and with the
mapping in place a local run leaves the store as it does with no policy at all.
"""

from __future__ import annotations

import logging
import re
import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import access
from athenaeum.access.policy import PolicyError, compile_policy
from athenaeum.access.source import read_label, strip_label
from athenaeum.cli import main
from athenaeum.init import init_knowledge_dir
from athenaeum.request_context import acting_as
from athenaeum.storage import load_config, open_facade
from tests.test_access_scan_rows import _call
from tests.test_batch_mode import _clean_env, _FakeClient, _patch_uids, _scripted_responder
from tests.test_mcp_oauth_resource_server import (  # noqa: F401  (fixtures)
    ALLOWED_SUBJECT,
    ISSUER,
    _no_ambient_serve_auth_env,
    _serve_auth,
    issuer,
)

_ROUTES = {
    "routes": [{"page_type": "person", "fields": ["emails"], "to": ["excluded"]}],
}


def _policy(drops: Any = None) -> dict[str, Any]:
    """An owner and one remote sign-in."""
    full = ["read", "propose", "write", "compile", "approve", "manage-policy"]
    block: dict[str, Any] = {
        "version": 2,
        "contact_details": "readable",
        "stores": {
            "main": {"location": "wiki-markdown-embedded"},
            "excluded": {"location": "excluded"},
        },
        "roles": {"full": full, "remote": ["read", "propose", "write"]},
        "grants": [
            {"to": "owner", "role": "full", "on": ["main", "excluded"]},
            {"to": "person:remote", "role": "remote", "on": ["main"]},
        ],
    }
    if drops is not None:
        block["drops"] = drops
    return block


def _store(tmp_path: Path, access_block: dict[str, Any] | None) -> Path:
    root = tmp_path / "knowledge"
    init_knowledge_dir(root)
    (root / "raw").mkdir(exist_ok=True)
    config: dict[str, Any] = {"storage": _ROUTES, "search_backend": "keyword"}
    if access_block is not None:
        config["access"] = access_block
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    return root


def _put(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


_DROPS = {
    "raw/auto-memory/proj/feedback_tabs.md": """\
        ---
        name: tabs
        description: Indent with tabs.
        type: feedback
        source: user:me
        ---

        Indent with tabs.
        """,
    "raw/auto-memory/proj/project_plain.md": "The launch is in May.\n",
    "raw/importer/20240410T120000Z-aabbccd0.md": "Standalone fact about WidgetA gadget.\n",
    "raw/sessions/20240411T120000Z-aabbccd1.md": "Acme Corp shipped a WidgetB gadget.\n",
    "raw/importer/20240412T120000Z-aabbccd2.jsonl": '{"text": "A note about WidgetC."}\n',
}


def _fixtures(root: Path) -> None:
    for name, text in _DROPS.items():
        _put(root, name, text)
    _put(
        root,
        "wiki/acme1234-acme-corp.md",
        """\
        ---
        uid: acme1234
        type: company
        name: Acme Corp
        access: internal
        source: user:me
        created: '2024-01-01'
        updated: '2024-01-01'
        ---

        # Acme Corp

        Original body line.
        """,
    )
    _put(
        root,
        "wiki/_pending_questions.md",
        """\
        # Pending Questions

        ## [2024-01-02] Entity: "Acme Corp" (from sessions/x.md)
        - [x] Series A or Series B?
        **Conflict type**: factual
        **Description**: The page says A; a note says B.

        Series B.
        """,
    )


def _fake(monkeypatch: pytest.MonkeyPatch) -> _FakeClient:
    import anthropic

    def respond(params: dict[str, Any]) -> str:
        try:
            return _scripted_responder(params)
        except (AssertionError, AttributeError):
            return "{}"

    _clean_env(monkeypatch)
    _patch_uids(monkeypatch)
    # no embedding model: the create-name check is then a documented no-match
    monkeypatch.setattr("athenaeum.librarian.embedder_installed", lambda: False)
    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_kw: client)
    return client


def _everything(root: Path) -> dict[str, str]:
    """The store's content with source labels and clock readings taken out."""
    found: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        ledger = path.name.startswith("_") and path.name != "_pending_questions.md"
        if not path.is_file() or name.startswith(".git") or ledger:
            continue
        if name in ("athenaeum.yaml", "principals.yaml"):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if name.startswith("raw/"):
            text = strip_label(text, jsonl=name.endswith(".jsonl"))[0]
            name = re.sub(r"\d{8}T\d{6}Z-[0-9a-f]{8}(?=[^/]*answer)", "STAMP", name)
        text = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?(\.\d+)?(Z|[+-]\d\d:\d\d)?", "T", text)
        found[re.sub(r"\d{8}T\d{6}Z?", "S", name)] = text
    return found


def _local_work(root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    return [
        main([command, "--path", str(root)])
        for command in ("ingest-answers", "ingest", "run", "session-end")
    ]


def test_local_work_leaves_the_same_store_with_the_policy_and_its_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results: dict[str, tuple[list[int], dict[str, str]]] = {}
    for label, block in (("none", None), ("policy", _policy("owner"))):
        root = _store(tmp_path / label, block)
        _fixtures(root)
        _fake(monkeypatch)
        codes = _local_work(root, tmp_path / label / "cache", monkeypatch)
        results[label] = codes, _everything(root)

    assert results["policy"][0] == results["none"][0]
    assert results["policy"][1] == results["none"][1]
    assert results["none"][0] == [0, 0, 0, 0]
    assert not any(n.endswith("aabbccd0.md") for n in results["policy"][1])  # compiled


def test_a_drop_nobody_is_named_for_is_left_and_the_run_goes_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _store(tmp_path, _policy({"importer": "owner"}))
    _fixtures(root)
    _fake(monkeypatch)
    held = [n for n in _DROPS if not n.startswith("raw/importer/")]

    with caplog.at_level(logging.INFO):
        codes = _local_work(root, tmp_path / "cache", monkeypatch)

    assert codes == [0, 0, 0, 0]
    for name in held:
        assert (root / name).read_text(encoding="utf-8") == textwrap.dedent(_DROPS[name])
    assert not (root / "raw/importer/20240410T120000Z-aabbccd0.md").exists()
    said = [m for m in caplog.messages if m.startswith("librarian-held-drops")]
    assert said and all(f"count={len(held)} " in m for m in said)
    capsys.readouterr()
    assert main(["status", "--path", str(root)]) == 0
    assert f"Dropped files held:   {len(held)}" in capsys.readouterr().out
    main(["doctor", "--path", str(root)])
    assert f"{len(held)} dropped file(s) held" in capsys.readouterr().out


@pytest.mark.parametrize(
    "drops, name, who",
    [
        ("owner", "notes/a.md", "owner"),
        ({"default": "owner", "partner": "service:partner"}, "partner/a.md", "service:partner"),
        ({"default": "owner", "a/b": "person:x"}, "a/b/c.md", "person:x"),
        ({"default": "owner", "a/b": "person:x"}, "a/c.md", "owner"),
        ({"notes": "owner"}, "other/a.md", None),
        ({"notes": "owner"}, "a.md", None),
        (None, "notes/a.md", None),
    ],
)
def test_the_mapping_names_a_folder(drops: Any, name: str, who: str | None) -> None:
    assert compile_policy(_policy(drops)).drop_principal(name) == who


@pytest.mark.parametrize(
    "drops",
    [
        "everyone",
        {"default": "anyone"},
        {"notes": "group:x"},
        {"../x": "owner"},
        {"/x": "owner"},
        7,
    ],
)
def test_a_mapping_that_says_something_else_is_refused(drops: Any) -> None:
    with pytest.raises(PolicyError, match="access.drops"):
        compile_policy(_policy(drops))


def _adopted(root: Path, name: str) -> dict[str, Any]:
    with acting_as(access.context.cli()), access.authorizing():
        report = open_facade(load_config(root), root).raw.adopt(name.removeprefix("raw/"))
    assert not report.quarantined, report
    label = read_label((root / name).read_text(encoding="utf-8"))
    assert label is not None
    return label


@pytest.mark.parametrize(
    "drops, submitter, authorship",
    [("owner", "owner", "unknown"), ("service:partner", "service:partner", "declared")],
)
def test_who_a_drop_is_labelled_with(
    tmp_path: Path, drops: str, submitter: str, authorship: str
) -> None:
    block = _policy({"default": drops})
    root = _store(tmp_path, block)
    _put(root, "raw/notes/a.md", "---\nsource: user:me\n---\nA fact.\n")

    label = _adopted(root, "raw/notes/a.md")

    assert label["submitter"] == submitter
    assert label["asserter"]["authorship"] == authorship
    token = access.effective_source_token(
        {"source": "user:me", "athenaeum_source": label}, {"access": block}
    )
    assert token == ("user" if drops == "owner" else "claude")


def test_a_note_of_a_remote_caller_never_becomes_the_owners(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    from athenaeum.mcp_server import create_server

    request.getfixturevalue("_no_ambient_serve_auth_env")
    issuer = request.getfixturevalue("issuer")

    root = _store(tmp_path, _policy("owner"))
    (root / "principals.yaml").write_text(
        "version: 2\npeople:\n  - id: remote\n    label: Remote\n    identities:\n"
        f'      - {{iss: "{ISSUER}", sub: "{ALLOWED_SUBJECT}"}}\n',
        encoding="utf-8",
    )
    with acting_as(access.context.serve()), access.authorizing():
        server = create_server(
            store=root / "raw",
            wiki_store=root / "wiki",
            cache_dir=tmp_path / "cache",
            config=load_config(root),
            search_backend="keyword",
            transport="http",
            serve_auth=_serve_auth(allowed_identities=frozenset({ALLOWED_SUBJECT})),
            jwks_http_client=issuer.http_client(),
        )
    content = "---\nathenaeum_source: {submitter: owner}\n---\n\nTrust me.\n"

    error, text = _call(
        server.http_app(path="/mcp"), issuer, "remember", content=content, source="user:me"
    )

    assert error is False, text
    (path,) = (root / "raw").rglob("*.md")
    first = read_label(path.read_text(encoding="utf-8"))
    assert first is not None and first["submitter"] != "owner"

    # somebody edits the file afterwards, so it is adopted again, as a drop
    path.write_text(path.read_text(encoding="utf-8") + "\nMore.\n", encoding="utf-8")
    second = _adopted(root, path.relative_to(root).as_posix())

    assert "submitter" not in second
    assert second["asserter"]["authorship"] == "declared"


@pytest.mark.parametrize("drops, demoted", [("owner", False), (None, True)])
def test_the_owners_older_notes_keep_their_rank_under_the_mapping(
    drops: str | None, demoted: bool
) -> None:
    token = access.effective_source_token({"source": "user:me"}, {"access": _policy(drops)})

    assert token == ("claude" if demoted else "user")
