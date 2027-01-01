# SPDX-License-Identifier: Apache-2.0
"""A uid look-up parses only the records that changed since the last one (athenaeum#4295).

A sensitive ``recall`` parsed every record of the location on every call, and a look-up
of a uid with no page parsed every page. Both now read through the persisted indexes,
which ``reindex`` and the server build before a caller needs them.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access, contact_index_cache, erasure, identity_resolution, pii, storage
from athenaeum.models import EntityIndex
from athenaeum.recall_service import _excluded_block_for_hit, entity_read, recall_search
from athenaeum.request_context import acting_as
from athenaeum.storage import local
from athenaeum.storage.authz import AccessDenied
from athenaeum.vault_grant import caller_vault_read_check
from tests import test_access_scan_rows as scan_rows
from tests.test_access_own_reads_policy_4171 import EXCLUDED, _call
from tests.test_access_scan_rows import _people, _permitted_server, _rows_of, _store
from tests.test_mcp_oauth_resource_server import _FakeIssuer

_no_ambient_serve_auth_env = scan_rows._no_ambient_serve_auth_env
issuer = scan_rows.issuer

COUNT = 12


def _person_config() -> dict[str, Any]:
    return scan_rows._person_config()


@pytest.fixture(autouse=True)
def _fresh_locations() -> Any:
    local._reset_store_locations()
    yield
    local._reset_store_locations()


def _corpus(tmp_path: Path) -> tuple[Any, Path, Path]:
    config = _person_config()
    knowledge = _people(tmp_path, COUNT)
    for i in range(COUNT):  # a word of its own, so a query can name one page
        page = knowledge / "wiki" / f"p{i:03d}.md"
        page.write_text(f"{page.read_text('utf-8')}\nmarker{i}x\n", "utf-8")
    records = knowledge / "excluded"
    return _store(tmp_path, config), knowledge, records


def _recall(store: Any, query: str, cache_dir: Path | None) -> str:
    with acting_as(access.context.cli(request_id="r")):
        return recall_search(
            store,
            query,
            3,
            search_backend="keyword",
            config=_person_config(),
            with_pii=True,
            cache_dir=cache_dir,
        )


def _emails(text: str) -> list[str]:
    """The addresses of the hits, in the order of the hits."""
    return [
        line.removeprefix("**emails:**").strip()
        for line in text.splitlines()
        if line.startswith("**emails:**")
    ]


def _record(path: Path, uid: str, email: str) -> None:
    path.write_text(f"---\nuid: {uid}\npii: true\nemails:\n  - {email}\n---\n", "utf-8")


def _parsed_records(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    parsed: list[str] = []
    real = pii.read_bounce_record
    monkeypatch.setattr(
        pii, "read_bounce_record", lambda p: parsed.append(Path(p).name) or real(p)
    )
    return parsed


def _parsed_pages(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from athenaeum import person_registry

    parsed: list[str] = []
    real_page = EntityIndex.read_page_record

    def page(fpath: Path, **kwargs: Any) -> Any:
        parsed.append(fpath.name)
        return real_page(fpath, **kwargs)

    real_front = person_registry.parse_frontmatter
    monkeypatch.setattr(EntityIndex, "read_page_record", staticmethod(page))
    monkeypatch.setattr(
        person_registry, "parse_frontmatter", lambda t: parsed.append("?") or real_front(t)
    )
    return parsed


# -- recall ------------------------------------------------------------------------------


def test_a_second_sensitive_recall_reads_only_the_records_it_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _knowledge, _records = _corpus(tmp_path)
    cache = tmp_path / "cache"
    first = _recall(store, "Person 3 Notes", cache)
    parsed = _parsed_records(monkeypatch)

    again = _recall(store, "Person 3 Notes", cache)

    assert _emails(again) == _emails(first) and len(_emails(again)) == 3
    assert len(parsed) == 3, parsed


def test_each_record_a_recall_returns_from_a_warm_cache_has_its_own_row(tmp_path: Path) -> None:
    store, _knowledge, _records = _corpus(tmp_path)
    cache = tmp_path / "cache"
    _recall(store, "Person Notes", cache)

    def rows(top_k: int) -> int:
        with acting_as(access.context.cli(request_id=f"r{top_k}")):
            _, audit, text = _rows_of(
                tmp_path,
                lambda: recall_search(
                    store,
                    "Person Notes",
                    top_k,
                    search_backend="keyword",
                    config=_person_config(),
                    with_pii=True,
                    cache_dir=cache,
                ),
            )
        assert text.count("**emails:**") == top_k, text
        return len([r for r in audit if r["location"] == EXCLUDED])

    one, five = rows(1), rows(5)

    assert five - one == 4


def _add(records: Path) -> None:
    (records / "p003-contact.md").unlink()
    _record(records / "a-new.md", "p003", "added@example.org")


def _change(records: Path) -> None:
    _record(records / "p003-contact.md", "p003", "changed-longer@example.org")


def _move(records: Path) -> None:
    (records / "sub").mkdir()
    (records / "p003-contact.md").rename(records / "sub" / "moved.md")


def _delete(records: Path) -> None:
    (records / "p003-contact.md").unlink()


def _rekey(records: Path) -> None:
    _record(records / "p003-contact.md", "p004", "p3@example.org")
    _record(records / "p004-contact.md", "p003", "p4@example.org")


def _duplicate_sorting_first(records: Path) -> None:
    _record(records / "a-first.md", "p003", "first@example.org")


@pytest.mark.parametrize(
    "edit", [_add, _change, _move, _delete, _rekey, _duplicate_sorting_first]
)
def test_a_record_another_process_edits_is_never_answered_stale(
    tmp_path: Path, edit: Any
) -> None:
    store, _knowledge, records = _corpus(tmp_path)
    cache = tmp_path / "cache"
    query = "marker3x marker4x"
    before = _emails(_recall(store, query, cache))
    assert before == ["p3@example.org", "p4@example.org"]

    edit(records)

    fresh = _emails(_recall(store, query, None))
    assert (fresh == before) is (edit is _move)  # a moved record answers as it did
    assert _emails(_recall(store, query, cache)) == fresh


def test_a_cache_that_names_the_wrong_record_is_not_believed_by_recall(tmp_path: Path) -> None:
    store, _knowledge, _records = _corpus(tmp_path)
    cache = tmp_path / "cache"
    expected = _emails(_recall(store, "Person 3", cache))
    (stored_at,) = (cache / "contact-index").glob("*.json")
    stored = json.loads(stored_at.read_text("utf-8"))
    entries = stored["records"]
    for i, j in zip(range(0, COUNT, 2), range(1, COUNT, 2), strict=True):
        one, two = entries[f"p{i:03d}-contact.md"], entries[f"p{j:03d}-contact.md"]
        one[1], two[1] = two[1], one[1]
    stored_at.write_text(json.dumps(stored), "utf-8")

    assert _emails(_recall(store, "Person 3", cache)) == expected


@pytest.mark.parametrize("warm", [False, True])
def test_a_refused_recall_is_the_same_whether_or_not_a_record_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warm: bool
) -> None:
    _store_, knowledge, records = _corpus(tmp_path)
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    if warm:
        _recall(_store_, "Person 3", cache)
    (records / "p003-contact.md").unlink()
    # As `athenaeum serve` does, a second store is open on the root, without the
    # policy's authorizer: it refuses a local agent the excluded location.
    other = storage.facade_for(knowledge, {"storage": _person_config()["storage"]})
    assert other is not None

    def outcome(uid: str) -> str:
        page = knowledge / "wiki" / f"{uid}.md"
        with acting_as(access.context.serve()), access.authorizing():
            try:
                return _excluded_block_for_hit(
                    page,
                    {"uid": uid, "type": "person"},
                    store=_store_,
                    config=_person_config(),
                    indexes={},
                    usage_classes=None,
                    cache_dir=cache,
                )
            except AccessDenied as exc:
                return f"refused {exc.location}"

    assert outcome("p004") == outcome("p003") == "refused excluded"


# -- a uid with no page ------------------------------------------------------------------


def test_a_look_up_of_a_uid_with_no_page_parses_no_unchanged_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _knowledge, _records = _corpus(tmp_path)
    cache = tmp_path / "cache"

    def read() -> str:
        with acting_as(access.context.cli(request_id="r")):
            return entity_read(
                store, "nobody", page_class="person", config=_person_config(), cache_dir=cache
            )

    read()
    parsed = _parsed_pages(monkeypatch)

    assert "entity not found" in read()
    assert parsed == []


# -- built before a caller waits ---------------------------------------------------------


def _warm(store: Any, tmp_path: Path, cache: Path, **kwargs: Any) -> None:
    identity_resolution.warm_record_indexes(
        store,
        _person_config(),
        surfaces=[],
        reader=storage.content_reader_for(tmp_path / "knowledge", _person_config()),
        cache_dir=cache,
        **kwargs,
    )


def _first_read_parses(
    store: Any, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[str], list[str]]:
    records, pages = _parsed_records(monkeypatch), _parsed_pages(monkeypatch)
    with acting_as(access.context.cli(request_id="r")):
        # An unknown uid needs the whole page index and no record.
        entity_read(
            store, "nobody", page_class="person", config=_person_config(), cache_dir=cache
        )
        text = entity_read(
            store,
            "p003",
            page_class="person",
            config=_person_config(),
            cache_dir=cache,
            include_excluded=True,
        )
    assert "p3@example.org" in text, text
    return records, [p for p in pages if p != "p003.md"]


def test_the_warm_up_builds_both_indexes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _knowledge, _records = _corpus(tmp_path)
    cache = tmp_path / "cache"
    with acting_as(access.context.cli()):
        _warm(store, tmp_path, cache)

    records, pages = _first_read_parses(store, cache, monkeypatch)

    assert set(records) == {"p003-contact.md"} and pages == []


def test_a_warm_up_out_of_time_parses_nothing_and_leaves_reads_right(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _knowledge, _records = _corpus(tmp_path)
    cache = tmp_path / "cache"
    parsed = _parsed_records(monkeypatch)
    with acting_as(access.context.cli()):
        _warm(store, tmp_path, cache, stop=lambda: True)

    assert parsed == []
    records, _pages = _first_read_parses(store, cache, monkeypatch)
    assert len(set(records)) == COUNT


def test_a_warm_up_that_cannot_read_a_record_does_not_fail(tmp_path: Path) -> None:
    store, _knowledge, records = _corpus(tmp_path)
    (records / "bad.md").write_bytes(b"---\nuid: \xff\n---\n")
    with acting_as(access.context.cli()):
        _warm(store, tmp_path, tmp_path / "cache")

    assert list((tmp_path / "cache" / "contact-index").glob("*.json"))


def _command_root(tmp_path: Path) -> Path:
    """A knowledge root a command can start on."""
    knowledge = _people(tmp_path, COUNT)
    config = _person_config()
    del config["access"]
    config["search_backend"] = "fts5"
    (knowledge / "athenaeum.yaml").write_text(json.dumps(config), "utf-8")
    return knowledge


def test_the_server_warm_up_is_permitted_under_an_access_policy(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _permitted_server(tmp_path, COUNT, issuer, monkeypatch)
    knowledge, cache = tmp_path / "knowledge", tmp_path / "cache"
    config = _person_config()
    with acting_as(access.context.serve()), access.authorizing():
        # The store as `athenaeum serve` opens it, with its per-caller vault check.
        held = storage.open_facade(
            config,
            knowledge,
            cache_dir=cache,
            vault_read_allowed=caller_vault_read_check(
                enforce=True, config=config, store=lambda: held
            ),
        )
        identity_resolution.start_warming_record_indexes(
            held,
            config,
            surfaces=[],
            reader=storage.content_reader_for(knowledge, config),
            cache_dir=cache,
        ).join(30)
    for kind in ("contact-index", "entity-index"):
        assert list((cache / kind).glob("*.json")), kind
    parsed = _parsed_records(monkeypatch)

    error, text = _call(app, issuer, "read_entity", uid="p001", entity_class="person")

    assert error is False, text
    assert set(parsed) == {"p001-contact.md"}


def test_the_server_warm_up_rows_name_the_warm_up_and_no_request(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _permitted_server(tmp_path, COUNT, issuer, monkeypatch)
    knowledge, cache = tmp_path / "knowledge", tmp_path / "cache"
    config = _person_config()

    def warm() -> None:
        with acting_as(access.context.serve()), access.authorizing():
            held = storage.open_facade(
                config,
                knowledge,
                cache_dir=cache,
                vault_read_allowed=caller_vault_read_check(
                    enforce=True, config=config, store=lambda: held
                ),
            )
            identity_resolution.start_warming_record_indexes(
                held,
                config,
                surfaces=[],
                reader=storage.content_reader_for(knowledge, config),
                cache_dir=cache,
            ).join(30)

    decisions, audit, _ = _rows_of(tmp_path, warm)

    on_records = [r for r in audit if r["location"] == EXCLUDED]
    assert on_records, audit
    assert {r["request_id"] for r in on_records} == {"index-warm-up"}
    assert not [r for r in [*audit, *decisions] if r.get("request_id") == "served-request"]


# -- no erasure key is asked for ---------------------------------------------------------


def _no_key_may_be_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every key source fails the test if it is asked."""

    def asked(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("an erasure key source was asked")

    for source in (
        erasure.LocalFileKeySource,
        erasure.KeychainKeySource,
        erasure.OnePasswordKeySource,
    ):
        monkeypatch.setattr(source, "load", asked)
        monkeypatch.setattr(source, "load_or_create", asked)


@pytest.mark.parametrize("key_source", ["local-file", "1password"])
def test_a_warm_up_and_a_sensitive_recall_ask_for_no_erasure_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key_source: str
) -> None:
    store, _knowledge, records = _corpus(tmp_path)
    cache = tmp_path / "cache"
    config = _person_config()
    if key_source == "1password":
        config["erasure"] = {
            "key_source": {"type": "1password", "ref": "op://vault/item/field"}
        }
    monkeypatch.setattr(scan_rows, "_person_config", lambda: config)
    _no_key_may_be_asked(monkeypatch)

    _warm(store, tmp_path, cache)  # cold
    _change(records)
    _warm(store, tmp_path, cache)  # a record changed
    assert "changed-longer@example.org" in _recall(store, "marker3x", cache)
    _record(records / "p003-contact.md", "p003", "again@example.org")
    assert "again@example.org" in _recall(store, "marker3x", cache)
    assert "again@example.org" in _recall(store, "marker3x", tmp_path / "cold")


def test_an_identifier_look_up_completes_the_digests_a_uid_look_up_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store_, _knowledge, records = _corpus(tmp_path)
    cache = tmp_path / "cache"

    def keyed() -> Any:
        with acting_as(access.context.cli(request_id="r")):
            return contact_index_cache.load_with_stats(records, cache)

    keyed()
    _record(records / "p003-contact.md", "p003", "new-address@example.org")
    with monkeypatch.context() as patch:
        _no_key_may_be_asked(patch)
        parsed = _parsed_records(patch)
        assert "new-address@example.org" in _recall(_store_, "marker3x", cache)
        assert "p003-contact.md" in parsed and "p007-contact.md" not in parsed
    parsed = _parsed_records(monkeypatch)

    index, stats = keyed()

    assert stats.reparsed == 1 and parsed == ["p003-contact.md"]
    found = index.all_by_identifier("new-address@example.org")
    assert [p.name for p in found] == ["p003-contact.md"]
    assert [p.name for p in index.all_by_identifier("p7@example.org")] == ["p007-contact.md"]


def test_reindex_builds_the_record_indexes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.cli import main

    knowledge = _command_root(tmp_path)
    cache = tmp_path / "cache"

    assert main(["reindex", "--path", str(knowledge), "--cache-dir", str(cache)]) == 0

    for kind in ("contact-index", "entity-index"):
        assert list((cache / kind).glob("*.json")), kind


@pytest.mark.parametrize(
    ("extra", "built"),
    [
        ((), ["contact-index", "entity-index"]),
        (("--transport", "http", "--sensitive-reads", "off"), ["entity-index"]),
    ],
    ids=["stdio", "sensitive-reads-off"],
)
def test_the_server_builds_the_record_indexes_in_the_background(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra: tuple[str, ...],
    built: list[str],
) -> None:
    from athenaeum import mcp_server
    from athenaeum.cli import main

    knowledge = _command_root(tmp_path)
    cache = tmp_path / "cache"
    served: list[bool] = []

    class _Server:
        def run(self, **_kwargs: Any) -> None:
            for thread in threading.enumerate():
                if thread.name == identity_resolution.WARM_THREAD_NAME:
                    thread.join(30)
            served.append(True)

    monkeypatch.setattr(mcp_server, "create_server", lambda **_kwargs: _Server())

    assert main(["serve", "--path", str(knowledge), "--cache-dir", str(cache), *extra]) == 0

    assert served == [True]
    found = [k for k in ("contact-index", "entity-index") if list((cache / k).glob("*.json"))]
    assert found == built


# -- a whole page in a vault, and a person registry outside the wiki folder --------------


def _vault_layout(knowledge: Path) -> Path:
    """Pages of type ``reference`` routed whole to the vault that also holds the records."""
    return knowledge / "excluded"


def _registry_layout(knowledge: Path) -> Path:
    """Person pages kept in a folder beside the wiki."""
    return knowledge / "people"


_LAYOUTS = {"vault": _vault_layout, "registry": _registry_layout}


class _Layout:
    def __init__(self, tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.name = name
        self.page_class = "reference" if name == "vault" else "person"
        self.config = _person_config()
        if name == "vault":
            self.config["storage"]["routes"].append({"page_type": "reference", "to": [EXCLUDED]})
        else:
            self.config["person_registry"] = {"root": "people"}
        monkeypatch.setattr(scan_rows, "_person_config", lambda: self.config)
        self.knowledge = _people(tmp_path, COUNT)
        self.pages = _LAYOUTS[name](self.knowledge)
        self.pages.mkdir(exist_ok=True)
        for i in range(COUNT):
            self.page(f"ref{i}.md", f"ref-{i}", f"body {i}")
        self.cache = tmp_path / "cache"
        self.store = _store(tmp_path, self.config)

    def page(self, name: str, uid: str, body: str) -> None:
        (self.pages / name).write_text(
            f"---\nuid: {uid}\nname: Secret Name {uid}\ntype: {self.page_class}\n---\n\n{body}\n",
            "utf-8",
        )

    def read(self, uid: str, cache_dir: Path | None, include: bool = True) -> str:
        with acting_as(access.context.cli(request_id="r")):
            return entity_read(
                self.store,
                uid,
                page_class=self.page_class,
                config=self.config,
                cache_dir=cache_dir,
                include_excluded=include,
            )


@pytest.fixture(params=sorted(_LAYOUTS))
def layout(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> _Layout:
    return _Layout(tmp_path, request.param, monkeypatch)


def test_a_second_look_up_of_a_missing_uid_parses_no_unchanged_file(
    layout: _Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    records, pages = _parsed_records(monkeypatch), _parsed_pages(monkeypatch)
    first = layout.read("nobody", layout.cache)
    assert len(records) + len(pages) >= 2 * COUNT  # the wiki pages and the layout's own
    records.clear()
    pages.clear()

    assert layout.read("nobody", layout.cache) == first
    assert "not found" in first
    assert (records, pages) == ([], [])

    layout.page("ref3.md", "ref-3", "changed")
    layout.read("nobody", layout.cache)
    assert len(records) + len(pages) == 1


def _page_added(at: _Layout) -> None:
    at.page("new.md", "ref-new", "added")


def _page_changed(at: _Layout) -> None:
    at.page("ref3.md", "ref-3", "a changed body")


def _page_renamed(at: _Layout) -> None:
    (at.pages / "ref3.md").rename(at.pages / "renamed.md")


def _page_deleted(at: _Layout) -> None:
    (at.pages / "ref3.md").unlink()


def _page_rekeyed(at: _Layout) -> None:
    at.page("ref3.md", "ref-new", "another uid")


def _page_retyped(at: _Layout) -> None:
    page = at.pages / "ref3.md"
    page.write_text(page.read_text("utf-8").replace(f"type: {at.page_class}", "type: tool"))


def _page_duplicated(at: _Layout) -> None:
    at.page("a-first.md", "ref-3", "the first")
    at.page("z-last.md", "ref-3", "the last")


def _page_hidden(at: _Layout) -> None:
    (at.pages / "ref3.md").rename(at.pages / ".ref3.md")


@pytest.mark.parametrize(
    "edit",
    [
        _page_added,
        _page_changed,
        _page_renamed,
        _page_deleted,
        _page_rekeyed,
        _page_retyped,
        _page_duplicated,
        _page_hidden,
    ],
)
def test_a_look_up_answers_as_an_uncached_one_right_after_an_edit(
    layout: _Layout, edit: Any
) -> None:
    uids = ("ref-3", "ref-4", "ref-new")
    before = {uid: layout.read(uid, layout.cache) for uid in uids}
    assert before == {uid: layout.read(uid, None) for uid in uids}
    assert "body 3" in before["ref-3"] and "not found" in before["ref-new"]

    edit(layout)

    fresh = {uid: layout.read(uid, None) for uid in uids}
    assert fresh != before
    assert {uid: layout.read(uid, layout.cache) for uid in uids} == fresh
    assert layout.read("ref-3", layout.cache, False) == layout.read("ref-3", None, False)


def test_a_file_that_could_not_be_read_is_read_again_next_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import entity_index_cache

    at = _Layout(tmp_path, "registry", monkeypatch)
    real = entity_index_cache.read_person_entry

    def refused(folder: Any, name: str) -> Any:
        if name == "ref3.md":
            raise AccessDenied("read", "people", None)
        return real(folder, name)

    with monkeypatch.context() as patch:
        patch.setattr(entity_index_cache, "read_person_entry", refused)
        assert "not found" in at.read("ref-3", at.cache)
        assert "body 4" in at.read("ref-4", at.cache)

    assert "body 3" in at.read("ref-3", at.cache)

    # Kept now, and still not found for a caller who may not read it.
    with monkeypatch.context() as patch:
        patch.setattr(entity_index_cache, "read_person_entry", refused)
        denied = at.read("ref-3", at.cache)
        assert denied == at.read("nobody", at.cache).replace("nobody", "ref-3")


@pytest.mark.parametrize("damage", ["", "{}", "[]", '{"format": 1, "root": "x", "people": 3}'])
def test_the_registry_cache_holds_no_name_and_a_damaged_one_is_rebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    at = _Layout(tmp_path, "registry", monkeypatch)
    expected = at.read("ref-3", at.cache)
    (stored,) = (at.cache / "entity-index").glob("people-*.json")
    text = stored.read_text("utf-8")
    assert "ref-3" in text and "Secret Name" not in text
    assert stored.stat().st_mode & 0o077 == 0

    stored.write_text(damage, "utf-8")

    assert at.read("ref-3", at.cache) == expected
    assert stored.read_text("utf-8") == text


def _audit_ops(tmp_path: Path, read: Any) -> tuple[list[tuple[str, str]], Any]:
    _, audit, answer = _rows_of(tmp_path, read)
    ops = [(r["op"], r["outcome"]) for r in audit if r["location"] == EXCLUDED]
    return sorted(ops), answer


def test_a_registry_look_up_writes_the_rows_an_uncached_one_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import recall_service
    from athenaeum.person_registry import PersonRegistry

    at = _Layout(tmp_path, "registry", monkeypatch)

    def rows(uid: str) -> list[tuple[str, str]]:
        decisions, _, _ = _rows_of(tmp_path, lambda: at.read(uid, at.cache))
        return sorted((r["resource"], r["outcome"]) for r in decisions)

    def reading_every_file(folder: storage.DirView, uid: str, _cache_dir: Path) -> Path | None:
        entry = PersonRegistry(folder.root).get_by_uid(uid)
        return None if entry is None else entry.path

    at.read("ref-3", at.cache)
    found, missing = rows("ref-3"), rows("nobody")
    monkeypatch.setattr(recall_service, "person_page_for_uid", reading_every_file)

    assert found == rows("ref-3")
    # One row fewer for a uid no unchanged file carries: no file is read.
    assert len(missing) == len(rows("nobody")) - 1


def test_a_vault_look_up_writes_the_rows_an_uncached_one_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = _Layout(tmp_path, "vault", monkeypatch)
    plain, _ = _audit_ops(tmp_path, lambda: at.read("ref-3", None))
    at.read("ref-3", at.cache)
    cached, _ = _audit_ops(tmp_path, lambda: at.read("ref-3", at.cache))
    assert cached == plain and ("read", "granted") in cached

    # Nothing is read for a uid no unchanged file carries, so no read is recorded.
    plain, _ = _audit_ops(tmp_path, lambda: at.read("nobody", None))
    cached, _ = _audit_ops(tmp_path, lambda: at.read("nobody", at.cache))
    assert plain == [("list", "granted"), ("read", "granted")]
    assert cached == [("list", "granted")]


def test_a_caller_with_no_right_to_the_vault_is_told_nothing_of_the_uid(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = _Layout(tmp_path, "vault", monkeypatch)
    app = scan_rows._server(tmp_path, at.knowledge, issuer)

    def ask(uid: str, include: bool) -> tuple[list[tuple[str, str]], Any]:
        args = {"uid": uid, "entity_class": "reference", "include_sensitive": include}
        ops, answer = _audit_ops(tmp_path, lambda: _call(app, issuer, "read_entity", **args))
        return ops, (answer[0], answer[1].replace(uid, "UID"))

    for include in (False, True):
        cold, warm = ask("ref-3", include), ask("ref-3", include)
        assert cold == warm
        assert warm[1] == ask("nobody", include)[1]
        assert "not found" in warm[1][1]
        # The right is asked for first, so the folder is not looked at, whatever the uid.
        assert warm[0].count(("read", "denied")) == 1
        assert warm[0].count(("list", "granted")) == warm[0].count(("read", "granted")) == 0
        assert warm[0] == ask("nobody", include)[0]


def test_the_warm_up_covers_both_layouts(
    layout: _Layout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with acting_as(access.context.cli()):
        identity_resolution.warm_record_indexes(
            layout.store,
            layout.config,
            surfaces=[],
            reader=storage.content_reader_for(layout.knowledge, layout.config),
            cache_dir=layout.cache,
        )
    records, pages = _parsed_records(monkeypatch), _parsed_pages(monkeypatch)

    assert "not found" in layout.read("nobody", layout.cache)
    assert (records, pages) == ([], [])


def test_a_warm_up_out_of_time_leaves_a_registry_look_up_right(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.entity_index_cache import person_pages_by_uid

    at = _Layout(tmp_path, "registry", monkeypatch)

    assert person_pages_by_uid(storage.dir_view(at.pages), at.cache, stop=lambda: True) == {}
    assert "body 3" in at.read("ref-3", at.cache)
