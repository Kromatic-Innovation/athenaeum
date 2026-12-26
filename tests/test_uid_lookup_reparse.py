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

from athenaeum import access, identity_resolution, pii, storage
from athenaeum.mcp_server import _excluded_block_for_hit, entity_read, recall_search
from athenaeum.models import EntityIndex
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
    return sorted(
        line.removeprefix("**emails:**").strip()
        for line in text.splitlines()
        if line.startswith("**emails:**")
    )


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
    _recall(store, "Person 3", cache)

    edit(records)

    cached = _recall(store, "Person 3", cache)
    assert _emails(cached) == _emails(_recall(store, "Person 3", None))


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
