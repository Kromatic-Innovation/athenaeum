# SPDX-License-Identifier: Apache-2.0
"""Local work under a policy with more than one principal (athenaeum#3293).

A file another program drops under ``raw/`` belongs to whoever ``access: drops:``
names; one nobody is named for is left alone and never ends a run; and with the
mapping in place a local run leaves the store as it does with no policy at all.
"""

from __future__ import annotations

import json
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
    fields = {"current_title": {"shape": "scalar", "writers": ["enrichment-service"]}}
    config: dict[str, Any] = {
        "storage": _ROUTES,
        "search_backend": "keyword",
        "librarian": {"corrections": {"fields": fields}},
    }
    if access_block is not None:
        config["access"] = access_block
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    return root


def _put(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


_BATCH = "".join(
    json.dumps(line) + "\n"
    for line in (
        {
            "record": "batch",
            "schema_version": 1,
            "submitter": "enrichment-service",
            "batch_id": "20240413T120000Z-9f3ac1d2",
            "created_at": "2024-04-13T12:00:00Z",
            "defaults": {},
        },
        {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "current_title",
            "value": "VP Engineering",
            "source": "user:me",
            "observed_at": "2024-04-13T11:00:00Z",
        },
    )
)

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
    "raw/enrichment/20240413T120000Z-aabbccd3.jsonl": _BATCH,
}


def _fixtures(root: Path) -> None:
    for name, text in _DROPS.items():
        _put(root, name, text)
    _put(
        root,
        "wiki/person-a.md",
        """\
        ---
        uid: person-a
        type: person
        name: Ada
        current_title: Engineer
        field_sources:
          current_title: claude:guess
        ---

        Ada.
        """,
    )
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

        ## [2024-01-02] Entity: "Acme Corp" (from sessions/20240411T120000Z-aabbccd1.md)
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
        ledger = path.name.startswith("_") and not path.name.startswith("_pending_questions")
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
    # and the work was done, not merely done alike
    content = results["policy"][1]
    assert not [n for n in content if n.startswith("raw/") and "aabbccd" in n]
    assert "current_title: VP Engineering" in content["wiki/person-a.md"]
    assert "Series A or Series B?" in content["wiki/_pending_questions_archive.md"]
    assert [n for n in content if "widgeta" in n.lower()]


def test_a_drop_that_arrives_after_the_listing_does_not_end_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every listing is made to miss the held files, as for one dropped just after it."""
    from athenaeum.storage.facade import RawSpace

    root = _store(tmp_path, _policy())
    _fixtures(root)
    _fake(monkeypatch)
    monkeypatch.setattr(RawSpace, "held", lambda self, config=None: [])
    monkeypatch.setattr(RawSpace, "settle_drops", lambda self, config=None: [])

    assert _local_work(root, tmp_path / "cache", monkeypatch) == [0, 0, 0, 0]


@pytest.mark.parametrize(
    "block", [None, _policy(), _policy("owner")], ids=["no-policy", "no-mapping", "owner"]
)
def test_a_linked_memory_scope_is_read_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, block: dict[str, Any] | None
) -> None:
    """A scope that links into an assistant's own folder is outside the raw store."""
    root = _store(tmp_path, block)
    home = tmp_path / "assistant"
    config = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    config["storage"]["intake_roots"] = [
        {"link": "raw/auto-memory/proj", "target": str(home / "projects" / "proj" / "memory")}
    ]
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    memory = home / "projects" / "proj" / "memory"
    _put(tmp_path, "assistant/projects/proj/memory/feedback_x.md", "Tabs.\n")
    _put(
        tmp_path,
        "assistant/projects/proj/memory/feedback_tabs.md",
        "---\nname: tabs\ntype: feedback\n---\n\nIndent with tabs.\n",
    )
    (root / "raw" / "auto-memory").mkdir(parents=True, exist_ok=True)
    (root / "raw" / "auto-memory" / "proj").symlink_to(memory)
    _fake(monkeypatch)

    assert _local_work(root, tmp_path / "cache", monkeypatch) == [0, 0, 0, 0]
    compiled = list((root / "wiki").glob("auto-*tabs*.md"))
    # with nobody named for it, a declared linked scope is held like any other drop
    held = block is not None and "drops" not in block
    assert bool(compiled) is not held


@pytest.mark.parametrize(
    "drops, demoted",
    [
        ("owner", False),
        ({"default": "owner", "a": "owner"}, False),
        ({"default": "owner", "partner": "service:partner"}, True),
        ({"notes": "owner"}, True),
        (None, True),
    ],
)
def test_an_unlabelled_claim_is_the_owners_only_when_every_drop_is(
    drops: Any, demoted: bool
) -> None:
    token = access.effective_source_token({"source": "user:me"}, {"access": _policy(drops)})

    assert token == ("claude" if demoted else "user")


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
        # ``ingest-answers`` still writes its ratified note into the source it names
        left = (root / name).read_text(encoding="utf-8")
        assert left.startswith(textwrap.dedent(_DROPS[name]))
        added = left[len(textwrap.dedent(_DROPS[name])) :]
        assert added.strip().startswith("> [!note] Ratified annotation") is bool(added)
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
    idp = request.getfixturevalue("issuer")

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
            jwks_http_client=idp.http_client(),
        )
    content = "---\nathenaeum_source: {submitter: owner}\n---\n\nTrust me.\n"

    error, text = _call(
        server.http_app(path="/mcp"), idp, "remember", content=content, source="user:me"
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
