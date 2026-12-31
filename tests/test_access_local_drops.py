# SPDX-License-Identifier: Apache-2.0
"""Local work under a policy with more than one principal (athenaeum#3293).

A file another program drops under ``raw/`` belongs to whoever ``access: drops:``
names; one nobody is named for is left alone and never ends a run; and with the
mapping in place a local run leaves the store as it does with no policy at all.
"""

from __future__ import annotations

import gc
import importlib.util
import json
import logging
import re
import shutil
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
from athenaeum.models import asserter_identity_key
from athenaeum.request_context import AccessDenied, acting_as
from athenaeum.storage import extra_intake_name, load_config, open_facade
from tests.test_access_scan_rows import _call
from tests.test_batch_mode import _clean_env, _FakeClient, _patch_uids, _scripted_responder
from tests.test_mcp_oauth_resource_server import (  # noqa: F401  (fixtures)
    ALLOWED_SUBJECT,
    ISSUER,
    _no_ambient_serve_auth_env,
    _serve_auth,
    issuer,
)

#: ``doctor`` checks the schedule: answer for it, whatever scheduler the host has.
pytestmark = pytest.mark.usefixtures("cron_host")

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
        if not path.is_file() or name.startswith(".git"):
            continue
        # the attribution key is made at random for each install
        if name in ("athenaeum.yaml", "principals.yaml", "excluded/_attribution/_key"):
            continue
        # names the sections of athenaeum.yaml, which differ between the two stores
        if name == "wiki/_store/settings-seen":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if name.startswith("raw/"):
            text = strip_label(text, jsonl=name.endswith(".jsonl"))[0]
            name = re.sub(r"\d{8}T\d{6}Z-[0-9a-f]{8}(?=[^/]*answer)", "STAMP", name)
        text = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?(\.\d+)?(Z|[+-]\d\d:\d\d)?", "T", text)
        if "_witness_anchors" in name:  # made at random, or read off a clock
            text = re.sub(r'"(ledger_id|line_hash)":"[^"]*"', r'"\1":"X"', text)
            text = re.sub(r'"monotonic_ns":\d+', '"monotonic_ns":0', text)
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
        # Each side its own machine: the witness ledger is one per home folder, so a
        # second side would mirror the first one's anchors. It is switched on here,
        # not left to the caller's environment, so that both sides are asked for one.
        home = tmp_path / label / "home"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", "1")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "synthetic-session")
        root = _store(tmp_path / label, block)
        _fixtures(root)
        _fake(monkeypatch)
        codes = _local_work(root, tmp_path / label / "cache", monkeypatch)
        # the run after a session's end mirrors the anchors that end made
        codes.append(main(["run", "--path", str(root)]))
        results[label] = codes, _everything(root)

    assert results["policy"][0] == results["none"][0]
    assert results["policy"][1] == results["none"][1]
    assert results["none"][0] == [0, 0, 0, 0, 0]
    if importlib.util.find_spec("athenaeum_witness") is not None:
        assert [n for n in results["policy"][1] if n.startswith("wiki/_witness_anchors/")]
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
        {"raw/notes": "owner"},
        {" notes": "owner"},
        {"notes": "service:librarian"},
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
    from tests.store_support import callers_store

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
            callers_store(root, load_config(root)),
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


@pytest.mark.parametrize(
    "block",
    [None, _policy(), _policy({"partner": "service:partner"}), _policy("owner")],
    ids=["no-policy", "no-mapping", "partner-only", "owner"],
)
def test_a_linked_scope_that_is_not_declared_does_not_end_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    block: dict[str, Any] | None,
) -> None:
    root = _store(tmp_path, block)
    home = tmp_path / "assistant"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    memory = home / "projects" / "proj" / "memory"
    _put(
        tmp_path,
        "assistant/projects/proj/memory/feedback_tabs.md",
        "---\nname: tabs\ntype: feedback\n---\n\nIndent with tabs.\n",
    )
    (root / "raw" / "auto-memory").mkdir(parents=True, exist_ok=True)
    (root / "raw" / "auto-memory" / "proj").symlink_to(memory)
    _fake(monkeypatch)

    assert _local_work(root, tmp_path / "cache", monkeypatch) == [0, 0, 0, 0]
    # nobody is named for it, so it is held from the first ingest on
    drops = None if block is None else block.get("drops")
    held = block is not None and drops != "owner"
    assert bool(list((root / "wiki").glob("auto-*tabs*.md"))) is not held
    assert ("storage.intake_roots does not declare" in caplog.text) is not held


def test_serve_says_at_the_start_that_local_drops_are_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from fastmcp import FastMCP

    monkeypatch.setattr(FastMCP, "run", lambda self, *a, **k: None)
    said = {}
    for label, block in (("no-mapping", _policy()), ("owner", _policy("owner"))):
        root = _store(tmp_path / label, block)
        assert main(["serve", "--path", str(root), "--cache-dir", str(tmp_path / "c")]) == 0
        said[label] = "local drops are held" in capsys.readouterr().err

    assert said == {"no-mapping": True, "owner": False}


# -- the owner's local work never depends on the access ledgers ---------------


_AT = {"audit": "access-audit.jsonl", "decisions": "access-decisions"}


def _break(cache: Path, ledger: str, how: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make *ledger* under *cache* fail as *how* says; returns what to give back.

    Only that ledger: a cache folder that cannot be written at all also stops the undo
    copy of a write, which is another matter.
    """
    from athenaeum.storage import local

    target = cache / _AT[ledger]
    if how == "unreadable":
        target.chmod(0o000)
    elif how == "full-disk":
        real = local._append_bytes  # every row of either ledger goes through it

        def full(k: Any, path: Path, anchor: Path, payload: bytes) -> None:
            if _AT[ledger] in str(path):
                raise OSError(28, "No space left on device")
            real(k, path, anchor, payload)

        monkeypatch.setattr(local, "_append_bytes", full)
    else:  # a torn line at the end of the ledger, and a torn head where there is one
        path = target if ledger == "audit" else target / "main.jsonl"
        with path.open("ab") as handle:
            handle.write(b'{"torn":')
        if ledger == "decisions":
            (target / "main.head.json").write_bytes(b'{"torn":')
    return target


def _read_and_write(root: Path, caller: Any, *, write: bool = True) -> None:
    """A read and a write of the sensitive location, which both ledgers record."""
    from athenaeum.storage import Ref

    with acting_as(caller), access.authorizing():
        # as a server opens its store: the policy's grant is the whole gate on a vault
        store = open_facade(
            load_config(root),
            root,
            vault_read_allowed=lambda _caller, _location: True,
            class_read_policy_unrestricted=True,
        )
        ref = Ref("pages", "person/u1.md", None, "excluded")
        if write:
            store.put(ref, b"---\nuid: u1\n---\n")
        assert store.read(ref)


@pytest.mark.parametrize("how", ["unreadable", "full-disk", "torn"])
@pytest.mark.parametrize("ledger", ["audit", "decisions"])
@pytest.mark.parametrize("who", ["cli", "hook", "scheduled", "remote"])
def test_a_ledger_that_fails_refuses_only_a_remote_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, who: str, ledger: str, how: str
) -> None:
    block = _policy("owner")
    block["grants"][1]["on"] = ["main", "excluded"]
    root = _store(tmp_path, block)
    (root / "principals.yaml").write_text(
        "version: 2\npeople:\n  - id: remote\n    label: Remote\n    identities:\n"
        '      - {iss: "https://idp.example.org/", sub: "sub-1"}\n',
        encoding="utf-8",
    )
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    key = asserter_identity_key({"iss": "https://idp.example.org/", "sub": "sub-1"})
    caller = {
        "cli": access.context.cli,
        "hook": access.context.hook,
        "scheduled": access.context.scheduled,
        "remote": lambda: access.context.http(key, "client-1"),
    }[who]()
    with acting_as(access.context.cli()), access.authorizing():
        # as a server does at start: the registry is the engine's own file to read
        open_facade(load_config(root), root)._authorizer.preload_principals()
    _read_and_write(root, access.context.cli())  # both ledgers exist and are sound
    write = who != "remote"  # the remote role reads a contact record, and no more
    _read_and_write(root, caller, write=write)  # allowed while the ledgers are sound
    target = _break(cache, ledger, how, monkeypatch)
    try:
        if who == "remote":
            # a torn line leaves the audit ledger appendable, and its rows are kept
            if not (ledger == "audit" and how == "torn"):
                with pytest.raises(OSError):
                    _read_and_write(root, caller, write=False)
        else:
            _read_and_write(root, caller)
    finally:
        if how == "unreadable":
            target.chmod(0o700)


def test_doctor_shows_the_rows_local_work_went_on_without(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.storage import local

    root = _store(tmp_path, _policy("owner"))
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    real = local._append_bytes

    def full(k: Any, path: Path, anchor: Path, payload: bytes) -> None:
        if "degradation" in str(path):
            return real(k, path, anchor, payload)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(local, "_append_bytes", full)
    _read_and_write(root, access.context.cli())
    monkeypatch.setattr(local, "_append_bytes", real)
    capsys.readouterr()

    main(["doctor", "--path", str(root), "--cache-dir", str(cache)])

    assert "access records could not be written" in capsys.readouterr().out


def _adopt_after_edit(root: Path, path: Path, n: int) -> dict[str, Any]:
    path.write_text(path.read_text(encoding="utf-8") + f"\nedit {n}\n", encoding="utf-8")
    return _adopted(root, path.relative_to(root).as_posix())


def _set_drops(root: Path, drops: Any) -> None:
    config = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    config["access"]["drops"] = drops
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")


_REMOTE_NOTE = (
    "---\nsource: user:me\nathenaeum_source:\n  submitter: https://idp.example.org/sub-1\n"
    "  asserter: {authorship: declared}\n---\n\nTrust me.\n"
)


@pytest.mark.parametrize(
    "first, later",
    [
        (_REMOTE_NOTE, "owner"),
        ("---\nsource: user:me\n---\nFrom the partner.\n", "owner"),
    ],
    ids=["remote-note", "partner-file-after-the-mapping-changed"],
)
def test_a_file_that_is_not_the_owners_never_becomes_theirs(
    tmp_path: Path, first: str, later: str
) -> None:
    root = _store(tmp_path, _policy({"default": "owner", "partner": "service:partner"}))
    path = _put(root, "raw/partner/a.md", first)
    _adopted(root, "raw/partner/a.md")
    for n in (2, 3, 4):
        if n == 3:
            _set_drops(root, later)
        label = _adopt_after_edit(root, path, n)

        assert label.get("submitter") != "owner", n
        assert label["asserter"]["authorship"] == "declared", n
        token = access.effective_source_token(
            {"source": "user:me", "athenaeum_source": label}, load_config(root)
        )
        assert token == "claude", n


def test_a_partners_file_stays_the_partners(tmp_path: Path) -> None:
    root = _store(tmp_path, _policy({"default": "owner", "partner": "service:partner"}))
    path = _put(root, "raw/partner/a.md", "A fact.\n")
    _adopted(root, "raw/partner/a.md")

    assert _adopt_after_edit(root, path, 2)["submitter"] == "service:partner"
    assert _adopt_after_edit(root, path, 3)["submitter"] == "service:partner"


def test_a_held_write_is_an_os_error_the_writers_pass_over() -> None:
    from athenaeum.storage.screen import HeldFileError, ScreeningError

    assert issubclass(HeldFileError, OSError)
    assert issubclass(HeldFileError, ScreeningError)


def test_doctor_names_a_folder_and_a_principal_that_are_not_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    drops = {"default": "owner", "Partner": "service:nobody"}
    root = _store(tmp_path, _policy(drops))
    _put(root, "raw/partner/a.md", "A fact.\n")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    capsys.readouterr()

    main(["doctor", "--path", str(root)])

    out = capsys.readouterr().out
    assert "no file is under raw/ in: Partner" in out
    assert "lists no service:nobody" in out


def test_a_policy_that_does_not_compile_is_said_not_thrown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum import decision_digest

    root = _store(tmp_path, _policy("everyone"))
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))

    def refused(*_a: Any, **_k: Any) -> Any:
        raise AccessDenied("put", "wiki-markdown-embedded", "policy-invalid")

    monkeypatch.setattr(decision_digest, "queue_digest", refused)
    capsys.readouterr()

    assert main(["decisions", "digest", "--path", str(root)]) == 2

    assert "does not compile" in capsys.readouterr().err


@pytest.mark.parametrize("read", [True, False])
def test_the_count_opens_no_file_nobody_could_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: bool
) -> None:
    """A named folder is never opened, and without reading no file is."""
    root = _store(tmp_path, _policy({"named": "owner"}))
    for name in ("raw/named/a.md", "raw/other/b.md"):
        _put(root, name, "A fact.\n")
    opened: list[str] = []
    from athenaeum.storage.backends.files import FilesBackend

    real = FilesBackend.read

    def seen(self: Any, key: Any, *args: Any, **kwargs: Any) -> Any:
        if key.namespace == "raw":
            opened.append(key.name)
        return real(self, key, *args, **kwargs)

    monkeypatch.setattr(FilesBackend, "read", seen)
    with acting_as(access.context.cli()), access.authorizing():
        held = open_facade(load_config(root), root).raw.held(read=read)

    assert held == ["other/b.md"]
    assert "named/a.md" not in opened
    assert read or opened == []


def test_the_held_count_without_a_scan_opens_no_raw_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.doctor import check_local_drops
    from athenaeum.status import _held_drop_count
    from athenaeum.storage import Ref
    from athenaeum.storage.backends.files import FilesBackend

    root = _store(tmp_path, _policy({"named": "owner"}))
    _put(root, "raw/other/new.md", "Never taken in.\n")
    opened: list[str] = []
    real = FilesBackend.read

    def seen(self: Any, key: Any, *args: Any, **kwargs: Any) -> Any:
        if key.namespace == "raw":
            opened.append(key.name)
        return real(self, key, *args, **kwargs)

    with acting_as(access.context.cli()), access.authorizing():
        config = load_config(root)
        store = open_facade(config, root)
        # one the store wrote itself: an exact count opens it to see it is unchanged
        note = Ref("raw", "other/written.md", None, "wiki-markdown-embedded")
        store.put(note, b"A fact.\n")
        monkeypatch.setattr(FilesBackend, "read", seen)
        check_local_drops(store, config, scan=True)
        assert opened == ["other/written.md"]
        opened.clear()

        assert _held_drop_count(store, config, read=False) == 1
        check_local_drops(store, config, scan=False)

    assert opened == []


@pytest.mark.parametrize(
    "drops, linked, compiled",
    [
        ("owner", "raw/auto-memory", True),
        (None, "raw/auto-memory", False),
        ({"default": "owner", "auto-memory": "service:partner"}, "raw/auto-memory/proj", False),
    ],
    ids=["owner-root-link", "unnamed-root-link", "partners-linked-scope"],
)
def test_an_undeclared_link_is_judged_like_its_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    drops: Any,
    linked: str,
    compiled: bool,
) -> None:
    root = _store(tmp_path, _policy(drops))
    home = tmp_path / "assistant"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    scope = "" if linked.endswith("proj") else "proj/"
    _put(
        tmp_path,
        f"assistant/projects/memory/{scope}feedback_tabs.md",
        "---\nname: tabs\ntype: feedback\n---\n\nIndent with tabs.\n",
    )
    link = root / linked
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_dir():
        shutil.rmtree(link)
    link.symlink_to(home / "projects" / "memory")
    _fake(monkeypatch)

    assert _local_work(root, tmp_path / "cache", monkeypatch) == [0, 0, 0, 0]

    assert bool(list((root / "wiki").glob("auto-*tabs*.md"))) is compiled
    assert ("it is behind a link, so its files get no label" in caplog.text) is not compiled


# -- what is behind a link is never labelled (athenaeum#4305) -----------------

_NOTE = "20240410T120000Z-aabbccd0.md"
_FACT = "Standalone fact about WidgetA gadget.\n"


def _linked_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drops: Any, at: str
) -> tuple[Path, Path]:
    """A store whose ``raw/`` folder *at* is a declared link into the projects folder."""
    root = _store(tmp_path, None if drops is None else _policy(drops))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "assistant"))
    outside = tmp_path / "assistant" / "projects" / "notes"
    original = _put(outside, _NOTE, _FACT)
    link = root / at
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside)
    config = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    config["storage"]["intake_roots"] = [{"link": at, "target": str(outside.resolve())}]
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    gc.collect()  # a store opened before the link was declared would not read it
    return root, original


def _compiled(root: Path, word: str) -> bool:
    return any(word in p.read_text(encoding="utf-8") for p in (root / "wiki").glob("[!_]*.md"))


@pytest.mark.parametrize("at", ["raw/notes", "raw/notes/sub"], ids=["folder", "subfolder"])
@pytest.mark.parametrize(
    "drops",
    [{"default": "owner", "notes": "service:partner"}, {"default": "service:partner"}],
    ids=["partners-folder", "partners-by-default"],
)
def test_a_partners_linked_notes_are_neither_compiled_nor_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    drops: Any,
    at: str,
) -> None:
    root, original = _linked_notes(tmp_path, monkeypatch, drops, at)
    _fake(monkeypatch)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))

    for command in ("ingest", "run", "run", "session-end"):
        assert main([command, "--path", str(root)]) == 0

    assert original.read_text(encoding="utf-8") == _FACT
    assert not _compiled(root, "WidgetA")
    assert "it is behind a link, so its files get no label" in caplog.text


@pytest.mark.parametrize("drops", [None, "owner"], ids=["no-policy", "owner"])
def test_the_owners_linked_notes_are_removed_only_with_an_undo_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drops: Any
) -> None:
    root, original = _linked_notes(tmp_path, monkeypatch, drops, "raw/notes")
    _fake(monkeypatch)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))

    for command in ("ingest", "run", "session-end"):
        assert main([command, "--path", str(root)]) == 0

    assert _compiled(root, "WidgetA")
    copies = [p.read_bytes() for p in (tmp_path / "cache" / "undo").glob("*.undo")]
    assert original.exists() is False
    assert [c for c in copies if _FACT.encode() in c]


def test_an_underscore_file_does_not_answer_for_a_linked_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path, _policy())
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "assistant"))
    memory = tmp_path / "assistant" / "projects" / "proj" / "memory"
    _put(memory, "_a.md", "---\nname: a\nmetadata:\n  type: feedback\n---\n\nAn index.\n")
    _put(memory, "feedback_tabs.md", "---\nname: tabs\ntype: feedback\n---\n\nUse tabs.\n")
    (root / "raw" / "auto-memory").mkdir(parents=True, exist_ok=True)
    (root / "raw" / "auto-memory" / "proj").symlink_to(memory)
    _fake(monkeypatch)

    assert _local_work(root, tmp_path / "cache", monkeypatch) == [0, 0, 0, 0]

    assert not list((root / "wiki").glob("auto-*.md"))
    assert (memory / "feedback_tabs.md").is_file()


@pytest.mark.parametrize("kind", ["linked", "absolute"])
@pytest.mark.parametrize("partners", [True, False], ids=["given-away", "owners"])
def test_a_second_intake_root_is_judged_by_its_own_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, partners: bool
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "assistant"))
    outside = tmp_path / "assistant" / "projects" / "second"
    memory = _put(
        outside,
        "proj/feedback_tabs.md",
        "---\nname: tabs\ntype: feedback\n---\n\nUse tabs.\n",
    )
    name = "second" if kind == "linked" else extra_intake_name(str(outside))[len("raw/") :]
    drops = {"default": "owner", name: "service:partner"} if partners else "owner"
    root = _store(tmp_path, _policy(drops))
    config = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    entry = "raw/second" if kind == "linked" else str(outside)
    config["recall"] = {"extra_intake_roots": ["raw/auto-memory", entry]}
    if kind == "linked":
        (root / "raw" / "second").symlink_to(outside)
        config["storage"]["intake_roots"] = [
            {"link": "raw/second", "target": str(outside.resolve())}
        ]
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    gc.collect()
    _fake(monkeypatch)

    assert _local_work(root, tmp_path / "cache", monkeypatch) == [0, 0, 0, 0]

    assert bool(list((root / "wiki").glob("auto-*tabs*.md"))) is not partners
    assert memory.exists() is partners


@pytest.mark.parametrize(
    "entries, mine",
    [
        (["raw/auto-memory/../second"], "auto-memory"),
        (["raw/second", "raw/alias"], "alias"),
        (["raw/alias", "raw/second"], "second"),
    ],
    ids=["dotted-name", "owners-name-last", "owners-name-first"],
)
def test_a_root_is_left_if_any_name_of_it_is_not_the_owners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entries: list[str], mine: str
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "assistant"))
    outside = tmp_path / "assistant" / "projects" / "second"
    memory = _put(
        outside,
        "proj/feedback_tabs.md",
        "---\nname: tabs\ntype: feedback\n---\n\nUse tabs.\n",
    )
    root = _store(tmp_path, _policy({"default": "service:partner", mine: "owner"}))
    config = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    config["recall"] = {"extra_intake_roots": entries}
    (root / "raw" / "auto-memory").mkdir(parents=True, exist_ok=True)
    (root / "raw" / "second").symlink_to(outside)
    declared = [{"link": "raw/second", "target": str(outside.resolve())}]
    if "raw/alias" in entries:
        (root / "raw" / "alias").symlink_to(outside)
        declared.append({"link": "raw/alias", "target": str(outside.resolve())})
    config["storage"]["intake_roots"] = declared
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    gc.collect()
    _fake(monkeypatch)

    # one folder under two names ends the index refresh of session-end with 1,
    # before and after this: the index refuses two roots with one prefix
    assert _local_work(root, tmp_path / "cache", monkeypatch)[:3] == [0, 0, 0]

    assert not list((root / "wiki").glob("auto-*tabs*.md"))
    assert memory.is_file()
