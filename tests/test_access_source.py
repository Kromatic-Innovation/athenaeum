# SPDX-License-Identifier: Apache-2.0
"""The engine-written source label of a raw item (athenaeum#3293)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import access
from athenaeum.access import source
from athenaeum.access.vocab import Authorship
from athenaeum.intake import persist_recovered_origin_session_id
from athenaeum.mcp_server import remember_write
from athenaeum.models import parse_frontmatter
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.storage import Key, Ref, RunLock, facade_for
from athenaeum.storage.authz import NoStamper
from athenaeum.storage.facade import open_store
from tests.storage.facade_support import _store_locations, facade  # noqa: F401
from tests.storage.test_screening import SentinelClassifier
from tests.storage.test_screening import config as screening_config

CORE_KEYS = {"v", "request_id", "signed_at", "store_id", "transport", "asserter", "content_digest"}
NOTE = "- met on Tuesday\n"


def stamp(context: RequestContext, name: str, data: bytes, config: dict | None = None) -> bytes:
    return source.stamper(config, None).stamp(context, Ref("raw", name), data)


def label_of(data: bytes, name: str = "a.md") -> dict[str, Any]:
    found = source.read_label(data.decode(), jsonl=name.endswith(".jsonl"))
    assert found is not None, data
    return found


def _open_kb(kb: Path) -> Any:
    """The store over the knowledge root *kb*, opened in the caller's context (so under
    ``authorizing()`` when the caller is inside it, as an entry point opens one)."""
    return open_store({"storage": {"history": "none"}}, kb, create=True)


def open_stamped(tmp_path: Path, config: dict | None = None, **kw: Any) -> Any:
    """A store opened the way every entry point opens one: inside ``authorizing()``."""
    with access.authorizing():
        return facade(tmp_path, config, **kw)


# -- every raw write carries the block ---------------------------------------------------


def test_every_raw_write_path_of_the_facade_carries_the_label(tmp_path: Path) -> None:
    """AC: every raw write carries the block.

    The facade has five raw write paths (put, a creating append, an append that screens
    the whole file, a transaction put, an adoption). Each calls the stamper, and
    ``authorizing()`` installs it on every store an entry point opens, so this drives
    each path through a store opened as an entry point does.
    """
    with acting_as(access.context.cli()):
        store = open_stamped(tmp_path, screening_config(), classifier=SentinelClassifier())
        store.raw.put("s/put.md", NOTE.encode())
        store.raw.append("s/append.md", b"- appended\n")  # screens the whole file
        store.raw.put("s/batch.jsonl", b'{"record":"batch","schema_version":1}\n{"a":1}\n')
        txn = store.transaction()
        txn.put("wiki-markdown-embedded", Key("raw", "s/txn.md"), b"- staged\n", expect=None)
        txn.commit()
        (tmp_path / "knowledge" / "raw" / "dropped").mkdir(parents=True)
        (tmp_path / "knowledge" / "raw" / "dropped" / "x.md").write_text(NOTE)
        assert store.raw.unadopted() == ["dropped/x.md"]
        store.raw.adopt()
        names = [x.meta.key.name for x in store.raw.list()]
    assert {"s/put.md", "s/append.md", "s/batch.jsonl", "s/txn.md", "dropped/x.md"} <= set(names)
    for name in names:
        assert source.read_label(store.raw.read(name).decode(), jsonl=name.endswith(".jsonl"))


def test_a_remember_write_through_the_facade_carries_the_label(tmp_path: Path) -> None:
    kb = tmp_path / "kb"
    (kb / "raw").mkdir(parents=True)
    with acting_as(access.context.stdio("Test Client")), access.authorizing():
        reply = remember_write(
            _open_kb(kb), "A fact.\n", "sessions", sources="user-stated:test"
        )
    written = Path(reply.splitlines()[0].removeprefix("Saved to "))
    label = label_of(written.read_bytes())
    assert CORE_KEYS <= set(label)
    assert label["transport"] == "mcp"
    assert label["asserter"]["authorship"] == "declared"


def test_underscore_ledgers_and_foreign_files_are_not_items(tmp_path: Path) -> None:
    ctx = access.context.cli()
    for name in ("_resolved_contradictions.jsonl", "x/_ledger.md", "notes.txt", "img.png"):
        assert stamp(ctx, name, b"abc") == b"abc"
    assert stamp(ctx, "x.md", b"\xff\xfe") == b"\xff\xfe"  # not UTF-8: left alone


# -- single-user output differs only by the block -----------------------------------------


@pytest.mark.parametrize("body", ["A fact.\n", "---\ntitle: T\nzeta: 1\n---\nA fact.\n"])
def test_single_user_remember_differs_from_today_only_by_the_block(
    tmp_path: Path, body: str
) -> None:
    """AC: single-user ``remember`` output differs from today only by the added block."""
    outputs: dict[str, str] = {}
    for mode in ("today", "stamped"):
        kb = tmp_path / mode
        (kb / "raw").mkdir(parents=True)
        kwargs: dict[str, Any] = dict(
            sources={"_source": "user-stated:t", "_model": "m-1", "_on_behalf_of": "pat"},
            stamp_env_provenance=False,
        )
        if mode == "stamped":
            with acting_as(access.context.cli()), access.authorizing():
                reply = remember_write(_open_kb(kb), body, "s", **kwargs)
        else:
            reply = remember_write(_open_kb(kb), body, "s", **kwargs)
        outputs[mode] = Path(reply.splitlines()[0].removeprefix("Saved to ")).read_text()
    stripped, had = source.strip_label(outputs["stamped"])
    assert had and stripped == outputs["today"]
    # the block is the last key of the frontmatter, so no other key moved
    meta, _ = parse_frontmatter(outputs["stamped"])
    assert list(meta)[-1] == "athenaeum_source"
    assert list(meta)[:-1] == list(parse_frontmatter(outputs["today"])[0])


# -- a caller's block is dropped and reported ---------------------------------------------


FORGED = (
    "---\nathenaeum_source:\n  v: 1\n  submitter: someone-else\n  asserter:\n"
    "    principal: boss\n    authorship: local-account\ntitle: T\n---\nBody\n"
)


def test_a_caller_block_is_dropped_and_reported_by_remember(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    kb = tmp_path / "kb"
    (kb / "raw").mkdir(parents=True)
    with acting_as(access.context.stdio("Client")), access.authorizing():
        with caplog.at_level("WARNING"):
            reply = remember_write(_open_kb(kb), FORGED, "s", sources="user-stated:t")
    assert "Note: The note's own `athenaeum_source:` was dropped" in reply
    assert "dropped a caller-supplied athenaeum_source" in caplog.text
    written = Path(reply.splitlines()[0].removeprefix("Saved to ")).read_text()
    label = label_of(written.encode())
    assert label["submitter"] != "someone-else"
    assert written.count("athenaeum_source") == 1
    assert "boss" not in written
    assert parse_frontmatter(written)[0]["title"] == "T"


@pytest.mark.parametrize("name", ["a.md", "a.jsonl"])
def test_the_stamper_drops_a_caller_block_from_a_request(
    name: str, caplog: pytest.LogCaptureFixture
) -> None:
    forged = (
        FORGED.encode()
        if name.endswith(".md")
        else (b'{"record":"batch","schema_version":1,"athenaeum_source":{"submitter":"x"}}\n')
    )
    with caplog.at_level("WARNING"):
        out = stamp(access.context.stdio("Client"), name, forged)
    assert "dropped a caller-supplied athenaeum_source" in caplog.text
    assert out.decode().count("athenaeum_source") == 1
    assert label_of(out, name)["submitter"] == "owner/Client"
    assert label_of(out, name)["on_behalf_of"] == "owner"


def forged_with_valid_digest(body: str = "Body\n") -> bytes:
    """A label a caller wrote by hand, with a digest that matches its body."""
    clean = f"---\ntitle: T\n---\n{body}"
    label = {
        "v": 1,
        "request_id": "req_forged",
        "signed_at": "2020-01-01T00:00:00Z",
        "store_id": "elsewhere",
        "transport": "cli",
        "submitter": "someone-else",
        "asserter": {"principal": "boss", "kind": "self", "authorship": "local-account"},
        "content_digest": source._digest(body, False),
    }
    return source._insert_markdown(clean, label).encode()


@pytest.mark.parametrize("who", ["cli", "hook", "scheduled", "hand_edit"])
def test_a_label_in_caller_data_is_never_kept_even_from_a_local_routine(
    who: str, caplog: pytest.LogCaptureFixture
) -> None:
    forged = forged_with_valid_digest()
    assert source.verify_label(forged.decode())  # self-consistent: the digest is no proof
    ctx = getattr(access.context, who)()
    with caplog.at_level("WARNING"):
        out = stamp(ctx, "a.md", forged)
    label = label_of(out)
    assert label["request_id"] != "req_forged" and label["store_id"] != "elsewhere"
    assert label["submitter"] != "someone-else"
    assert "boss" not in out.decode() and out.decode().count("athenaeum_source") == 1
    assert "dropped a caller-supplied athenaeum_source" in caplog.text


def test_a_new_item_put_with_a_forged_label_gets_the_engines(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with acting_as(access.context.cli()):
        store = open_stamped(tmp_path)
        with caplog.at_level("WARNING"):
            store.raw.put("s/new.md", forged_with_valid_digest())
    label = label_of(store.raw.read("s/new.md"))
    assert label["submitter"] == "owner" and label["request_id"] != "req_forged"
    assert "dropped a caller-supplied athenaeum_source" in caplog.text


# -- the core is identical after compile ---------------------------------------------------


def core_of(data: bytes, name: str = "a.md") -> dict[str, Any]:
    label = label_of(data, name)
    return {k: v for k, v in label.items() if k not in ("filed", "arrival")}


def test_no_routine_rewrites_the_core(tmp_path: Path, content_reader: Any) -> None:
    """AC: the core is identical after compile.

    Compile reads raw items through ``discover_auto_memory_files`` /
    ``discover_raw_files`` and back-fills frontmatter through ``_stamp_in_place``
    (``persist_recovered_origin_session_id``, ``insert_memory_class``). None of them
    rewrites the label: the core is found again, by ``request_id``, byte for byte.
    """
    from athenaeum.intake import discover_raw_files
    from athenaeum.memory_class_backfill import insert_memory_class

    kb = tmp_path / "kb"
    (kb / "raw").mkdir(parents=True)
    with acting_as(access.context.stdio("Client")), access.authorizing():
        reply = remember_write(_open_kb(kb), "A fact.\n", "sessions", sources="user-stated:t")
    path = Path(reply.splitlines()[0].removeprefix("Saved to "))
    before = core_of(path.read_bytes())

    with acting_as(access.context.scheduled()), access.authorizing(), RunLock(kb) as lock:
        assert persist_recovered_origin_session_id(path, "sess-1", lock=lock)
    text = path.read_text()
    assert "originSessionId: sess-1" in text
    updated = insert_memory_class(text, "episodic")
    assert updated is not None
    path.write_text(updated)

    files = discover_raw_files(_open_kb(kb), None, reader=content_reader)
    assert [f.path for f in files] == [path]
    after = core_of(path.read_bytes())
    assert after == before
    assert after["request_id"] == before["request_id"]
    assert source.verify_label(path.read_text())


def test_a_put_over_an_item_by_a_local_routine_keeps_the_core(tmp_path: Path) -> None:
    with acting_as(access.context.stdio("Client")):
        store = open_stamped(tmp_path)
        store.raw.put("s/a.md", b"---\ntitle: T\n---\nBody\n")
    first = store.raw.read("s/a.md")
    edited = first.replace(b"title: T", b"title: T\nmemory_class: episodic")
    with acting_as(access.context.scheduled()):
        store.raw.put("s/a.md", edited)
    assert core_of(store.raw.read("s/a.md"), "a.md") == core_of(first)


def test_a_put_over_an_item_carries_the_stored_core_whatever_label_the_data_has(
    tmp_path: Path,
) -> None:
    with acting_as(access.context.stdio("Client")):
        store = open_stamped(tmp_path)
        store.raw.put("s/a.md", b"---\ntitle: T\n---\nBody\n")
    first = store.raw.read("s/a.md")
    with acting_as(access.context.cli()):
        store.raw.put("s/a.md", forged_with_valid_digest("Edited\n"))  # a different label
        forged = store.raw.read("s/a.md")
        store.raw.put("s/a.md", b"no label at all\n")  # none
        bare = store.raw.read("s/a.md")
    assert core_of(forged) == core_of(first) == core_of(bare)
    assert b"someone-else" not in forged and b"Edited" in forged
    assert source.strip_label(bare.decode())[0] == "no label at all\n"


def test_a_legacy_item_without_a_label_stays_without_one_when_rewritten() -> None:
    out = source.stamper(None, None).carry(
        access.context.cli(), Ref("raw", "s/legacy.md"), forged_with_valid_digest(), b"legacy\n"
    )
    assert b"athenaeum_source" not in out


# -- authorship ----------------------------------------------------------------------------


def test_no_reserved_authorship_value_is_produced() -> None:
    """AC: no reserved authorship value is produced, by any entry point's caller."""
    contexts = [
        access.context.cli(),
        access.context.hook(),
        access.context.hand_edit(),
        access.context.scheduled(),
        access.context.serve(),
        access.context.http(("https://idp.example", "u1"), "client-1"),
        access.context.http(None, None),
        access.context.http(("https://idp.example", "u1"), "c", verified=False),
        access.context.stdio("Client"),
        access.context.file_drop(source="inbox"),
        access.context.arrival(("https://idp.example", "u1")),
        access.context.arrival(),
        RequestContext(),
        RequestContext.system("unattributed"),
    ]
    reserved = {a.value for a in Authorship.RESERVED}
    seen = set()
    for ctx in contexts:
        for name in ("a.md", "a.jsonl"):
            out = stamp(ctx, name, b"x\n")
            seen.add(label_of(out, name)["asserter"]["authorship"])
    assert seen <= {"unknown", "declared", "local-account"}
    assert not seen & reserved


def test_authorship_is_declared_for_agents_and_local_account_for_local_writes() -> None:
    def authorship(ctx: RequestContext) -> str:
        return label_of(stamp(ctx, "a.md", b"x\n"))["asserter"]["authorship"]

    assert authorship(access.context.http(("https://idp.example", "u1"), "c")) == "declared"
    assert authorship(access.context.stdio("Client")) == "declared"
    assert authorship(access.context.cli()) == "local-account"
    assert authorship(access.context.hook()) == "local-account"
    assert authorship(access.context.file_drop()) == "unknown"


def test_the_verified_remote_principal_reaches_the_item() -> None:
    ctx = access.context.http(("https://idp.example", "u-17"), "client-9", host="laptop")
    label = label_of(stamp(ctx, "a.md", b"x\n"))
    assert label["submitter"].endswith("/client-9")
    assert label["on_behalf_of"] == label["asserter"]["principal"]
    assert label["on_behalf_of"].endswith("u-17")
    assert label["host"] == "laptop"


def test_caller_extras_are_routed_into_declared_fields() -> None:
    body = (
        b"---\nmodel: m-1\non_behalf_of: pat\nasserter:\n  type: person\n"
        b"  iss: https://idp.example\n  sub: s-1\n---\nBody\n"
    )
    label = label_of(stamp(access.context.stdio("Client"), "a.md", body))
    assert label["declared"]["model"] == "m-1"
    assert label["declared"]["on_behalf_of"] == "pat"
    assert label["declared"]["asserter"]["sub"] == "s-1"
    assert label["originator"].endswith("s-1")
    assert "model" not in label  # the engine does not know the model: only the caller said
    # frontmatter the caller wrote is untouched
    assert (
        parse_frontmatter(stamp(access.context.stdio("Client"), "a.md", body).decode())[0]["model"]
        == "m-1"
    )


# -- drops ----------------------------------------------------------------------------------


MULTI = {
    "access": {
        "version": 2,
        "operator": "person:ada",
        "stores": {"main": {"location": "wiki-markdown-embedded"}},
        "grants": [
            {"to": "owner", "rights": ["read", "compile", "approve"], "on": "main"},
            {"to": "service:librarian", "rights": ["read", "compile"], "on": "main"},
        ],
    }
}


def test_a_drop_is_attributed_to_the_owner_on_a_single_principal_install() -> None:
    label = label_of(stamp(access.context.file_drop(), "inbox/x.md", b"x\n"))
    assert label["store_id"] == "intake:inbox"
    assert label["submitter"] == "owner"
    assert label["asserter"]["authorship"] == "unknown"


def test_a_drop_has_no_submitter_on_a_multi_principal_install() -> None:
    label = label_of(stamp(access.context.file_drop(), "inbox/x.md", b"x\n", MULTI))
    assert "submitter" not in label
    assert label["store_id"] == "intake:inbox"


def test_an_adopted_drop_is_labelled_as_a_drop_even_with_its_own_block(tmp_path: Path) -> None:
    with acting_as(access.context.scheduled()):
        store = open_stamped(tmp_path, screening_config(), classifier=SentinelClassifier())
        drop = tmp_path / "knowledge" / "raw" / "dropped"
        drop.mkdir(parents=True)
        (drop / "x.md").write_text(FORGED)
        store.raw.adopt()
    label = label_of(store.raw.read("dropped/x.md"))
    assert label["transport"] == "file-drop"
    assert label["store_id"] == "intake:dropped"
    assert label["submitter"] == "owner"


# -- the digest and the shape ------------------------------------------------------------------


def test_the_digest_covers_the_body_and_detects_a_change() -> None:
    out = stamp(access.context.cli(), "a.md", b"---\ntitle: T\n---\nBody\n")
    assert source.verify_label(out.decode())
    assert not source.verify_label(out.decode().replace("Body", "Bodz"))
    assert source.verify_label(out.decode().replace("title: T", "title: U"))  # frontmatter-only


def test_a_note_without_frontmatter_gets_a_block_and_strips_back() -> None:
    out = stamp(access.context.cli(), "a.md", b"Plain note\n")
    assert out.startswith(b"---\nathenaeum_source:\n")
    assert source.strip_label(out.decode()) == ("Plain note\n", True)


def test_a_batch_envelope_keeps_its_shape_and_gains_the_key() -> None:
    from athenaeum.corrections import parse_batch_envelope

    batch = b'{"record":"batch","schema_version":1,"batch_id":"b1","created_at":"t"}\n{"x":1}\n'
    out = stamp(access.context.cli(), "a.jsonl", batch)
    first, _, rest = out.decode().partition("\n")
    assert rest == '{"x":1}\n'
    assert parse_batch_envelope(first) is not None
    assert json.loads(first)["batch_id"] == "b1"
    assert source.strip_label(out.decode(), jsonl=True)[0].endswith('{"x":1}\n')
    # a first line that is not a JSON object gets a line of its own
    plain = stamp(access.context.cli(), "b.jsonl", b"not json\n")
    assert plain.decode().endswith("\nnot json\n")
    assert source.strip_label(plain.decode(), jsonl=True) == ("not json\n", True)


def test_the_label_is_valid_yaml_with_the_core_keys() -> None:
    out = stamp(access.context.stdio("My Client"), "a.md", b"x\n")
    block = yaml.safe_load(out.decode().split("---\n")[1])["athenaeum_source"]
    assert CORE_KEYS <= set(block)
    assert block["v"] == 1 and block["content_digest"].startswith("sha256:")
    assert "filed" not in block and "arrival" not in block  # the envelope is not ours


# -- the storage seam -------------------------------------------------------------------------


def test_only_the_write_that_creates_an_item_is_stamped(tmp_path: Path) -> None:
    with acting_as(access.context.cli()):
        store = open_stamped(tmp_path)
        store.raw.append("s/log.md", b"first\n")
        store.raw.append("s/log.md", b"second\n")
    text = store.raw.read("s/log.md").decode()
    assert text.count("athenaeum_source") == 1 and text.endswith("first\nsecond\n")


def test_a_store_opened_outside_an_entry_point_stamps_nothing(tmp_path: Path) -> None:
    store = facade(tmp_path)
    with acting_as(access.context.cli()):
        store.raw.put("a.md", b"abc")
    assert store.raw.read("a.md") == b"abc"
    assert isinstance(store._stamper, NoStamper)


def test_an_explicit_stamper_wins_over_the_installed_one(tmp_path: Path) -> None:
    with access.authorizing():
        store = open_store(
            {"storage": {"history": "none"}},
            tmp_path / "k",
            create=True,
            cache_dir=tmp_path / "c",
            stamper=NoStamper(),
        )
    assert isinstance(store._stamper, NoStamper)


# -- items a directory view creates ---------------------------------------------------------


def test_a_directory_view_stamps_a_new_raw_item_and_keeps_the_core_of_a_rewrite(
    tmp_path: Path,
) -> None:
    """The one seam of every dir_view raw creator: a create is stamped, a rewrite keeps the core."""
    from athenaeum.storage import dir_view

    with acting_as(access.context.cli()):
        store = open_stamped(tmp_path)  # noqa: F841 - holds the store the view belongs to
        raw = dir_view(tmp_path / "knowledge" / "raw")
        raw.files.put("s/a.md", b"first\n")
        created = (tmp_path / "knowledge" / "raw" / "s" / "a.md").read_bytes()
        raw.files.put("s/a.md", b"second\n")  # a rewrite: the stored core is carried over
        rewritten = (tmp_path / "knowledge" / "raw" / "s" / "a.md").read_bytes()
        raw.files.put("s/a.md", forged_with_valid_digest("third\n"))  # a different label
        forged = (tmp_path / "knowledge" / "raw" / "s" / "a.md").read_bytes()
        raw.files.put("s/b.jsonl", b'{"record":"batch","schema_version":1}\n', expect=None)
        dir_view(tmp_path / "knowledge" / "wiki").files.put("p.md", b"a page\n")
        (tmp_path / "knowledge" / "raw" / "_ledger.jsonl").parent.mkdir(exist_ok=True)
        raw.files.put("_ledger.jsonl", b'{"x":1}\n')
    base = tmp_path / "knowledge"
    assert source.verify_label(created.decode())
    assert core_of(rewritten) == core_of(created)
    assert source.strip_label(rewritten.decode())[0] == "second\n"
    assert core_of(forged) == core_of(created) and forged.count(b"athenaeum_source") == 1
    assert b"someone-else" not in forged and b"third" in forged
    assert source.verify_label((base / "raw" / "s" / "b.jsonl").read_text(), jsonl=True)
    assert (base / "wiki" / "p.md").read_bytes() == b"a page\n"
    assert (base / "raw" / "_ledger.jsonl").read_bytes() == b'{"x":1}\n'


def test_the_correction_batch_writer_stamps_its_batch(tmp_path: Path) -> None:
    from athenaeum.corrections import parse_batch_envelope
    from athenaeum.rules import write_correction_batch

    with acting_as(access.context.scheduled()):
        store = open_stamped(tmp_path)
        path = write_correction_batch(store=store, source="rules", submitter="t", records=[])
    text = path.read_text()
    assert source.verify_label(text, jsonl=True)
    assert label_of(text.encode(), path.name)["submitter"] == "service:librarian"
    assert parse_batch_envelope(text.partition("\n")[0]) is not None


def test_the_import_memory_stager_stamps_a_staged_copy(tmp_path: Path) -> None:
    from athenaeum._cmd_import_memory import _stage_file, discover_project_memories

    root = tmp_path / "claude-projects"
    note = root / "proj-a" / "memory" / "topic.md"
    note.parent.mkdir(parents=True)
    note.write_text("content of topic\n")
    project = discover_project_memories(root)[0]
    with acting_as(access.context.cli()):
        store = open_stamped(tmp_path)
        staged = _stage_file(store, project, project.files[0])
    assert source.strip_label(staged.read_text()) == ("content of topic\n", True)
    assert note.read_text() == "content of topic\n"  # the user's own note is not touched


# -- drops: owner on a single-principal install, quarantine on a multi-principal one -----------


def _drop(tmp_path: Path, name: str = "dropped/x.md") -> Path:
    path = tmp_path / "knowledge" / "raw" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(NOTE)
    return path


def test_an_adopted_drop_on_a_single_principal_install_belongs_to_the_owner(
    tmp_path: Path,
) -> None:
    with acting_as(access.context.scheduled()):
        store = open_stamped(tmp_path, screening_config(), classifier=SentinelClassifier())
        _drop(tmp_path)
        report = store.raw.adopt()
    assert report.adopted == ["dropped/x.md"] and report.quarantined == []
    label = label_of(store.raw.read("dropped/x.md"))
    assert label["submitter"] == "owner" and label["store_id"] == "intake:dropped"


def test_a_drop_on_a_multi_principal_install_is_held_in_quarantine(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = {**screening_config(), **MULTI}
    with acting_as(access.context.scheduled()):
        store = open_stamped(tmp_path, config, classifier=SentinelClassifier())
        path = _drop(tmp_path)
        store.raw.put("s/own.md", b"- written through the store\n")
        with caplog.at_level("WARNING"):
            report = store.raw.adopt()
        assert report.adopted == [] and report.quarantined == ["dropped/x.md"]
        assert report.unadopted == ["dropped/x.md"]
        assert store.raw.unadopted() == ["dropped/x.md"]
        assert "dropped/x.md" not in [x.meta.key.name for x in store.raw.list()]
        with pytest.raises(Exception, match="held in quarantine"):
            store.raw.append("dropped/x.md", b"- more\n")
    assert "held in quarantine" in caplog.text
    assert path.read_text() == NOTE  # untouched, nothing deleted: it can be attributed later
    # a write through the store is not a drop
    assert source.verify_label(store.raw.read("s/own.md").decode())


def test_only_dropped_intake_items_are_held() -> None:
    held = source.stamper(MULTI, None)
    drop = access.context.file_drop()
    assert held.holds_drop(drop, Ref("raw", "d/x.md"))
    assert held.holds_drop(drop, Ref("raw", "d/x.jsonl"))
    assert not held.holds_drop(drop, Ref("raw", "d/_ledger.jsonl"))
    assert not held.holds_drop(drop, Ref("raw", "d/x.txt"))
    assert not held.holds_drop(access.context.cli(), Ref("raw", "d/x.md"))
    assert not source.stamper(None, None).holds_drop(drop, Ref("raw", "d/x.md"))


# -- a real compile run leaves the core alone ------------------------------------------------


def test_a_librarian_compile_run_leaves_every_raw_core_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC: the core is identical after compile (a real run, with a fake model client).

    The run compiles the stamped auto-memory item into a wiki entry (retire is off, so
    the item stays in the intake tree) and its label is byte for byte the one written.
    """
    from unittest.mock import MagicMock

    import anthropic as anthropic_mod

    from athenaeum.librarian import run
    from athenaeum.merge import AUTO_WIKI_PREFIX
    from tests.test_librarian_auto_memory import (
        _git_init,
        _write_am,
        _write_clusters,
        _write_config,
    )

    client = MagicMock()
    client.messages.create.return_value = MagicMock(content=[MagicMock(text="{}")])
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
    monkeypatch.setattr(
        "athenaeum.retire.default_projects_root", lambda: tmp_path / "_no_such_projects_root"
    )
    monkeypatch.setattr(
        "athenaeum.retire.resolve_cache_dir", lambda *a, **k: tmp_path / "_no_such_cache_dir"
    )
    kb = tmp_path / "knowledge"
    scope = kb / "raw" / "auto-memory" / "-proj-home"
    _write_am(
        scope,
        "user_berlin.md",
        name="Berlin address",
        session="sess-1",
        turn=3,
        body="The owner lives in Berlin, Germany.",
    )
    _write_clusters(
        kb,
        [
            {
                "cluster_id": "home-0001",
                "member_paths": ["-proj-home/user_berlin.md"],
                "centroid_score": 1.0,
                "rationale": "singleton",
            }
        ],
    )
    _write_config(kb)
    with (kb / "athenaeum.yaml").open("a") as cfg:
        cfg.write("librarian:\n  retire: false\n")  # the item stays in the intake tree
    (kb / "wiki").mkdir(parents=True, exist_ok=True)
    item = scope / "user_berlin.md"
    stamped = stamp(
        access.context.stdio("Client"), "auto-memory/-proj-home/user_berlin.md", item.read_bytes()
    )
    item.write_bytes(stamped)
    _git_init(kb)
    before = core_of(stamped)

    with acting_as(access.context.scheduled()), access.authorizing():
        kb_store = facade_for(kb)  # as the entry point opens it: under authorizing()
        assert run(kb_store, kb_store, kb_store) == 0

    assert list((kb / "wiki").glob(f"{AUTO_WIKI_PREFIX}*.md")), "the run compiled the item"
    assert core_of(item.read_bytes()) == before  # still there, label untouched
    assert source.verify_label(item.read_text())


# -- a rewrite trusts only what the store has adopted or written ---------------------------------


def forged_core_text() -> str:
    """A dropped file's own label: valid digest, submitter owner, authorship local-account."""
    body = "dropped body\n"
    label = {
        "v": 1,
        "request_id": "req_forged",
        "signed_at": "2020-01-01T00:00:00Z",
        "store_id": "wiki-markdown-embedded",
        "transport": "cli",
        "submitter": "owner",
        "asserter": {"principal": "owner", "kind": "self", "authorship": "local-account"},
        "content_digest": source._digest(body, False),
    }
    return source._insert_markdown(f"---\ntitle: T\n---\n{body}", label)


@pytest.mark.parametrize("through", ["facade", "view"])
def test_a_routine_rewriting_an_unadopted_drop_does_not_carry_its_forged_core(
    tmp_path: Path, through: str
) -> None:
    from athenaeum.storage import dir_view

    with acting_as(access.context.scheduled()):
        store = open_stamped(tmp_path, screening_config(), classifier=SentinelClassifier())
        path = _drop(tmp_path, "dropped/x.md")
        path.write_text(forged_core_text())
        assert store.raw.unadopted() == ["dropped/x.md"]
        edited = forged_core_text().replace("title: T", "title: T\nmemory_class: episodic")
        if through == "facade":
            store.raw.put("dropped/x.md", edited.encode())
        else:
            dir_view(tmp_path / "knowledge" / "raw").files.put("dropped/x.md", edited.encode())
        report = store.raw.adopt()
    label = label_of(path.read_bytes())
    assert "req_forged" not in path.read_text() and path.read_text().count("athenaeum_source") == 1
    assert label["transport"] == "file-drop" and label["store_id"] == "intake:dropped"
    assert label["asserter"]["authorship"] == "unknown"  # not the forged local-account
    assert "memory_class: episodic" in path.read_text()  # the routine's edit is kept
    assert store.raw.unadopted() == [] and report.failed == []


def test_a_routine_rewriting_a_held_multi_principal_drop_is_refused(tmp_path: Path) -> None:
    config = {**screening_config(), **MULTI}
    with acting_as(access.context.scheduled()):
        store = open_stamped(tmp_path, config, classifier=SentinelClassifier())
        path = _drop(tmp_path, "dropped/x.md")
        path.write_text(forged_core_text())
        with pytest.raises(Exception, match="held in quarantine"):
            store.raw.put("dropped/x.md", b"rewritten\n")
    assert path.read_text() == forged_core_text()


@pytest.mark.parametrize("through", ["facade", "view"])
def test_an_adopted_item_keeps_its_core_over_repeated_rewrites_when_screening_is_on(
    tmp_path: Path, through: str
) -> None:
    from athenaeum.storage import dir_view

    with acting_as(access.context.stdio("Client")):
        store = open_stamped(tmp_path, screening_config(), classifier=SentinelClassifier())
        store.raw.put("s/a.md", b"---\ntitle: T\n---\nBody\n")
    first = store.raw.read("s/a.md")
    with acting_as(access.context.scheduled()):
        for n in range(3):  # each rewrite must find the previous one adopted
            text = f"---\ntitle: T{n}\n---\nBody\n".encode()
            if through == "facade":
                store.raw.put("s/a.md", text)
            else:
                dir_view(tmp_path / "knowledge" / "raw").files.put("s/a.md", text)
    assert core_of(store.raw.read("s/a.md")) == core_of(first)
    assert store.raw.unadopted() == []


@pytest.mark.parametrize("install", ["single", "multi"])
@pytest.mark.parametrize("rewrite", ["facade", "view"])
@pytest.mark.parametrize("case", ["append-creates", "append-to-existing"])
def test_a_view_append_is_recorded_so_a_later_rewrite_keeps_the_engine_core(
    tmp_path: Path, install: str, rewrite: str, case: str
) -> None:
    """A raw item a view appends to is the store's own, as one it puts is.

    A view append that creates an item stamps it, and one that extends an item the store
    already holds adds a chunk; either way the ledger records the bytes now stored, so a
    later rewrite with screening on carries the engine core instead of re-stamping the
    item as a drop, and a multi-principal install does not hold it in quarantine.
    """
    from athenaeum.storage import dir_view

    config = {**screening_config(), **(MULTI if install == "multi" else {})}
    with acting_as(access.context.stdio("Client")):
        store = open_stamped(tmp_path, config, classifier=SentinelClassifier())
        raw = dir_view(tmp_path / "knowledge" / "raw")
        if case == "append-creates":
            raw.files.append("s/a.md", b"---\ntitle: T\n---\nfirst\n")
        else:
            store.raw.put("s/a.md", b"---\ntitle: T\n---\nfirst\n")
            raw.files.append("s/a.md", b"- appended\n")
        before = store.raw.read("s/a.md")
        assert store.raw.unadopted() == []
    with acting_as(access.context.scheduled()):
        text = b"---\ntitle: T2\n---\nrewritten\n"
        if rewrite == "facade":
            store.raw.put("s/a.md", text)
        else:
            dir_view(tmp_path / "knowledge" / "raw").files.put("s/a.md", text)
    after = store.raw.read("s/a.md")
    label = label_of(after)
    assert core_of(after) == core_of(before)
    assert label["transport"] != "file-drop"
    assert label["asserter"]["authorship"] == "declared"
    assert store.raw.unadopted() == []


def test_a_view_append_to_an_unadopted_drop_does_not_adopt_its_forged_core(
    tmp_path: Path,
) -> None:
    """Recording a view append never vouches for a dropped file nothing has adopted."""
    from athenaeum.storage import dir_view

    with acting_as(access.context.scheduled()):
        store = open_stamped(tmp_path, screening_config(), classifier=SentinelClassifier())
        path = _drop(tmp_path, "dropped/x.md")
        path.write_text(forged_core_text())
        dir_view(tmp_path / "knowledge" / "raw").files.append("dropped/x.md", b"- more\n")
        assert store.raw.unadopted() == ["dropped/x.md"]
        store.raw.put("dropped/x.md", forged_core_text().encode())
    label = label_of(path.read_bytes())
    assert "req_forged" not in path.read_text()
    assert label["transport"] == "file-drop"
    assert label["asserter"]["authorship"] == "unknown"


def test_a_view_append_to_a_held_multi_principal_drop_leaves_it_held(tmp_path: Path) -> None:
    """The multi-principal variant (athenaeum#3885): a view append onto a held drop.

    On a multi-principal install a dropped file no principal is mapped to is held in
    quarantine. A directory-view append is not refused for that (the facade's append is),
    but it adopts nothing and vouches for nothing: the file keeps its own bytes plus the
    chunk, stays unadopted, and a later write through the store is still refused.
    """
    from athenaeum.storage import dir_view

    config = {**screening_config(), **MULTI}
    with acting_as(access.context.scheduled()):
        store = open_stamped(tmp_path, config, classifier=SentinelClassifier())
        path = _drop(tmp_path, "dropped/x.md")
        path.write_text(forged_core_text())
        dir_view(tmp_path / "knowledge" / "raw").files.append("dropped/x.md", b"- more\n")
        assert store.raw.unadopted() == ["dropped/x.md"]
        with pytest.raises(Exception, match="held in quarantine"):
            store.raw.put("dropped/x.md", forged_core_text().encode())
        with pytest.raises(Exception, match="held in quarantine"):
            store.raw.append("dropped/x.md", b"- again\n")
    assert path.read_text() == forged_core_text() + "- more\n"
    assert store.raw.unadopted() == ["dropped/x.md"]


def test_a_facade_raw_write_records_each_location_with_its_own_bytes(tmp_path: Path) -> None:
    """Per-location marking of the facade's ``_write`` (athenaeum#3885).

    Raw routes to one location in every configuration the tests can build, so a second
    target is forced here: one that already holds the item under another core, so the
    two locations store different bytes. The adoption ledger tracks the home location,
    and must record what the home location stores, not what the other one does.
    """
    from athenaeum.storage.facade import DEFAULT_ADAPTER_NAME
    from athenaeum.storage.routing import resolve

    with acting_as(access.context.cli()):
        store = open_stamped(tmp_path, screening_config(), classifier=SentinelClassifier())
        ref = Ref("raw", "s/a.md")
        ((home, home_key),) = resolve(ref, None, config=store._config)  # type: ignore[misc]
        assert home == DEFAULT_ADAPTER_NAME
        other = store._locations["vault"].backend
        other.put(home_key, stamp(access.context.cli(), "s/a.md", b"- elsewhere\n"), expect=None)
        seeded = other.read(home_key)
        store._resolve = lambda r, f: [(home, home_key), ("vault", home_key)]  # type: ignore[method-assign]
        store.raw.put("s/a.md", b"- one chunk\n")
        stored_home = store.raw.read("s/a.md")
        stored_other = other.read(home_key)
    assert core_of(stored_other) == core_of(seeded)  # the other location kept its own core
    assert core_of(stored_home) != core_of(stored_other)  # so the two differ
    assert store.raw.unadopted() == []  # the home location is recorded as it is stored


def test_a_write_to_several_locations_stamps_a_new_item_once_and_carries_each_core(
    tmp_path: Path,
) -> None:
    """Raw routes to one location in every configuration the tests can build.

    The per-target loop is still driven here with two stored cores through the helper.
    """
    stamper_ = source.stamper(None, None)
    ref = Ref("raw", "s/a.md")
    one = stamper_.stamp(access.context.cli(), ref, b"one\n")
    two = stamper_.stamp(access.context.cli(), ref, b"two\n")
    assert core_of(one) != core_of(two)
    for stored in (one, two):
        out = stamper_.carry(access.context.cli(), ref, b"new\n", stored)
        assert core_of(out) == core_of(stored)
