# SPDX-License-Identifier: Apache-2.0
"""Identifier look-ups follow the contact-details right (athenaeum#4229).

A caller without read on the location holding contact records gets the same answer
whether or not an address is known, and a read of one entity says only that contact
details are withheld. The owner's own command line, hooks and the librarian are
unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access, contact_patterns, identity_resolution, pii
from athenaeum.config_core import resolve_cache_dir as _cache_dir
from athenaeum.request_context import AccessDenied, acting_as
from tests.store_support import unopened_store
from tests.test_access_scan_rows import (
    EXCLUDED,
    FEW,
    _call,
    _fresh_locations,
    _local_call,
    _people,
    _person_config,
    _rows_of,
    _server,
    _store,
    issuer,
)
from tests.test_mcp_oauth_resource_server import ALLOWED_SUBJECT, ISSUER, _FakeIssuer
from tests.test_mcp_oauth_resource_server import (
    _no_ambient_serve_auth_env as _env_fixture,
)

_no_ambient_serve_auth_env = _env_fixture
__all__ = ["_fresh_locations", "issuer"]

KNOWN, SECOND, UNKNOWN = "p1@example.org", "second.one@example.org", "nobody@example.org"


def _knowledge(tmp_path: Path) -> Path:
    """Three people; the second has two addresses, one known only to the record."""
    knowledge = _people(tmp_path, FEW)
    record = (
        pii.contacts_surface_root(unopened_store(knowledge), _person_config()) / "p001-contact.md"
    )
    record.write_text(
        "---\nuid: p001\npii: true\nemails:\n  - p1@example.org\n"
        "  - Second.One@Example.org\n---\n",
        encoding="utf-8",
    )
    return knowledge


def grant_contacts(monkeypatch: pytest.MonkeyPatch, knowledge: Path) -> None:
    """Give the remote identity read on the contact records, before a server starts."""
    from tests import test_access_scan_rows as rows

    config = _person_config()
    config["access"]["grants"].append(
        {"to": "person:me-remote", "role": "remote", "on": [EXCLUDED]}
    )
    monkeypatch.setattr(rows, "_person_config", lambda: config)
    # A served process also asks the location's own declaration (athenaeum#3176).
    declared = pii.contacts_surface_root(unopened_store(knowledge), _person_config()) / "_store"
    declared.mkdir()
    reader = {"iss": ISSUER, "sub": ALLOWED_SUBJECT}
    (declared / "access.yaml").write_text(
        json.dumps(
            {
                "version": 1,
                "store_id": "st_q7m2xk4vwz5d",
                "roles": {"reader": {"rights": ["read"], "members": [reader]}},
            }
        ),
        encoding="utf-8",
    )


def _recall(app: Any, issuer: _FakeIssuer, query: str, **args: Any) -> str:
    error, text = _call(app, issuer, "recall", query=query, **args)
    assert error is False, text
    return text


@pytest.mark.parametrize("sensitive", [False, True])
@pytest.mark.parametrize(
    "query", [KNOWN, KNOWN.upper(), SECOND, "who is " + KNOWN + "?"]
)
def test_a_known_address_is_answered_as_an_unknown_one(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    query: str,
    sensitive: bool,
) -> None:
    app = _server(tmp_path, _knowledge(tmp_path), issuer)
    args: dict[str, Any] = {"include_sensitive": sensitive}

    known = _recall(app, issuer, query, **args)
    unknown = _recall(app, issuer, UNKNOWN, **args)
    asked = identity_resolution._detect_email_handle(query)
    assert asked is not None

    assert known.replace(contact_patterns.normalize_identifier(asked), UNKNOWN) == unknown
    assert "p001" not in known and "Person 1" not in known


def test_both_answers_cost_the_same_work(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _server(tmp_path, _knowledge(tmp_path), issuer)
    _recall(app, issuer, "warm@example.org")

    def opened(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a contact record was opened")

    monkeypatch.setattr(pii, "read_bounce_record", opened)
    monkeypatch.setattr(identity_resolution, "prepare_excluded_index", opened)
    rows = [
        _rows_of(tmp_path, lambda: _recall(app, issuer, query))[:2]
        for query in (KNOWN, UNKNOWN)
    ]

    shapes = [
        [(row.get("resource"), row.get("location"), row.get("outcome")) for row in part]
        for pair in rows
        for part in pair
    ]
    assert shapes[0:2] == shapes[2:4]


def test_an_address_a_readable_page_carries_is_found_as_before(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    from athenaeum import registry
    from athenaeum.storage import local

    knowledge = _knowledge(tmp_path)
    page = knowledge / "wiki" / "p002.md"
    page.write_text(
        page.read_text(encoding="utf-8") + "\nWrite to public@example.org.\n",
        encoding="utf-8",
    )
    store = _store(tmp_path, _person_config())
    with acting_as(access.context.cli()):
        registry.body_email_index_state(knowledge / "wiki").put(
            registry.build_body_email_index(store), expect=local.ANY
        )
    app = _server(tmp_path, knowledge, issuer)

    found = json.loads(_recall(app, issuer, "public@example.org"))

    assert (found["resolved"], found["uid"]) == (True, "p002")
    assert (found["contact_values"], found["redactions"]) == ([], [])


@pytest.mark.parametrize("sensitive", [False, True])
def test_an_entity_read_says_only_that_contact_details_are_withheld(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    sensitive: bool,
) -> None:
    knowledge = _knowledge(tmp_path)
    (
        pii.contacts_surface_root(unopened_store(knowledge), _person_config()) / "p002-contact.md"
    ).unlink()
    app = _server(tmp_path, knowledge, issuer)

    def facts(uid: str) -> dict[str, Any]:
        error, text = _call(
            app,
            issuer,
            "read_entity",
            uid=uid,
            entity_class="person",
            include_sensitive=sensitive,
        )
        assert error is False, text
        read = json.loads(text)
        for page_only in ("uid", "page_path", "frontmatter", "body", "footnotes"):
            read.pop(page_only)
        return read

    with_record, without = facts("p001"), facts("p002")

    assert with_record == without
    assert with_record["contact_details_withheld"] is True
    assert with_record["contact_record_path"] is None
    assert with_record["redactions"] == []
    assert with_record["do_not_email"]["marked"] is False


def _marked(knowledge: Path) -> None:
    record = (
        pii.contacts_surface_root(unopened_store(knowledge), _person_config()) / "p001-contact.md"
    )
    record.write_text(
        "---\nuid: p001\npii: true\nemails:\n  - p1@example.org\n"
        'do_not_email: "asked at p1@example.org"\n---\n',
        encoding="utf-8",
    )


def _copy_marks(tmp_path: Path, knowledge: Path, config: Any = None, **ctx_args: Any) -> None:
    from athenaeum import librarian
    from tests.test_librarian_run_phases import _make_ctx

    config = config or _person_config()
    _store(tmp_path, config)
    ctx = _make_ctx(tmp_path, knowledge_root=knowledge, **ctx_args)
    ctx.config = config
    with acting_as(access.context.cli()):
        librarian._run_do_not_email_copy_phase(ctx)


@pytest.mark.parametrize("rights", [None, ["read"]], ids=["may-file", "read-only"])
def test_a_record_mark_is_shown_from_the_page_and_no_record_is_opened(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    rights: list[str] | None,
) -> None:
    from tests import test_access_scan_rows as rows

    if rights is not None:
        config = _person_config()
        config["access"]["roles"]["remote"] = rights
        monkeypatch.setattr(rows, "_person_config", lambda: config)
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    _copy_marks(tmp_path, knowledge)
    app = _server(tmp_path, knowledge, issuer)

    def opened(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a contact record was opened")

    monkeypatch.setattr(pii, "read_bounce_record", opened)

    error, text = _call(app, issuer, "read_entity", uid="p001", entity_class="person")

    assert error is False, text
    state = json.loads(text)["do_not_email"]
    assert state["marked"] is True
    assert (state["reason"], state["observed_at"]) == (None, None)
    assert KNOWN not in text


def test_the_copy_of_a_mark_is_a_page_change_made_once(tmp_path: Path) -> None:
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    pages = sorted((knowledge / "wiki").glob("p*.md"))
    record = (
        pii.contacts_surface_root(unopened_store(knowledge), _person_config()) / "p001-contact.md"
    )
    kept = record.read_bytes()

    _copy_marks(tmp_path, knowledge)
    once = [page.read_text(encoding="utf-8") for page in pages]
    _copy_marks(tmp_path, knowledge)

    assert [page.read_text(encoding="utf-8") for page in pages] == once
    assert ["do_not_email: true" in text for text in once] == [False, True, False]
    assert "asked at" not in once[1] and "do_not_email_" not in once[1]
    assert record.read_bytes() == kept  # the send guards read it as before


def test_the_engine_still_reads_a_mark_from_the_record(tmp_path: Path) -> None:
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    store = _store(tmp_path, _person_config())

    with acting_as(access.context.cli()):
        found = identity_resolution.resolve_handle_query(
            store, store, KNOWN, config=_person_config(), with_pii=True
        )

    assert found is not None
    assert [v.do_not_email.marked for v in found.contact_values] != []
    assert all(v.do_not_email.marked for v in found.contact_values)


def test_a_caller_who_may_read_the_records_resolves_as_before(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    knowledge = _knowledge(tmp_path)
    grant_contacts(monkeypatch, knowledge)
    app = _server(tmp_path, knowledge, issuer)

    found = json.loads(_recall(app, issuer, SECOND))
    _, text = _call(app, issuer, "read_entity", uid="p001", entity_class="person")

    assert (found["resolved"], found["uid"]) == (True, "p001")
    assert [m["value_count"] for m in found["redactions"]] == [2]
    assert "contact_details_withheld" not in json.loads(text)


@pytest.mark.parametrize("caller", ["cli", "hook", "scheduled", "librarian"])
def test_the_engines_own_callers_resolve_as_before(tmp_path: Path, caller: str) -> None:
    from athenaeum.request_context import RequestContext

    _knowledge(tmp_path)
    store = _store(tmp_path, _person_config())
    who = (
        RequestContext.system("librarian")
        if caller == "librarian"
        else getattr(access.context, caller)()
    )

    with acting_as(who):
        found = identity_resolution.resolve_handle_query(
            store, store, SECOND, config=_person_config(), cache_dir=tmp_path / "cache"
        )

    assert found is not None
    assert (found.resolved, found.uid) == (True, "p001")


def test_a_local_server_answers_its_owner_as_before(
    tmp_path: Path, _no_ambient_serve_auth_env: Any
) -> None:
    server = _server(tmp_path, _knowledge(tmp_path), None)

    error, text = _local_call(server, "recall", query=KNOWN)
    _, read = _local_call(server, "read_entity", uid="p001", entity_class="person")

    assert error is False, text
    assert json.loads(text)["uid"] == "p001"
    assert "contact_details_withheld" not in json.loads(read)


@pytest.mark.parametrize("field", ["emails", "alt_emails"])
def test_a_listing_predicate_on_an_address_tells_nothing(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any, field: str
) -> None:
    app = _server(tmp_path, _knowledge(tmp_path), issuer)

    def listed(value: str) -> str:
        predicate = {"fields": field, "kind": "substring", "value": value}
        error, text = _call(
            app, issuer, "enumerate_entities", entity_type="person", predicates=[predicate]
        )
        assert error is False, text
        return text

    assert listed(KNOWN) == listed(UNKNOWN)


def test_remembering_an_address_answers_alike(
    tmp_path: Path, issuer: _FakeIssuer, _no_ambient_serve_auth_env: Any
) -> None:
    import re

    app = _server(tmp_path, _knowledge(tmp_path), issuer)

    def remembered(value: str) -> tuple[bool, str]:
        error, text = _call(app, issuer, "remember", content=f"Spoke with {value}.")
        return error, re.sub(r"[0-9a-fTZ-]{6,}(\.md)?", "#", text)

    assert remembered(KNOWN) == remembered(UNKNOWN)


@pytest.mark.parametrize("rights", [None, ["read"]], ids=["may-file", "read-only"])
def test_a_read_without_the_right_costs_the_same_with_and_without_a_record(
    tmp_path: Path,
    issuer: _FakeIssuer,
    _no_ambient_serve_auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    rights: list[str] | None,
) -> None:
    from tests import test_access_scan_rows as rows

    if rights is not None:
        config = _person_config()
        config["access"]["roles"]["remote"] = rights
        monkeypatch.setattr(rows, "_person_config", lambda: config)
    knowledge = _knowledge(tmp_path)
    (
        pii.contacts_surface_root(unopened_store(knowledge), _person_config()) / "p002-contact.md"
    ).unlink()
    _marked(knowledge)
    app = _server(tmp_path, knowledge, issuer)
    args = {"entity_class": "person"}
    _call(app, issuer, "read_entity", uid="p000", **args)  # the indexes are built once

    def cost(uid: str) -> list[Any]:
        decisions, audit, _ = _rows_of(
            tmp_path, lambda: _call(app, issuer, "read_entity", uid=uid, **args)
        )
        return [
            [(r.get("resource"), r.get("location"), r.get("outcome")) for r in part]
            for part in (decisions, audit)
        ]

    assert cost("p001") == cost("p002")


# -- athenaeum#4229: the copy of a mark -------------------------------------


def _records(knowledge: Path) -> Path:
    return pii.contacts_surface_root(unopened_store(knowledge), _person_config())


def _mark_record(knowledge: Path, uid: str, extra: str = "") -> None:
    (_records(knowledge) / f"{uid}-contact.md").write_text(
        f"---\nuid: {uid}\npii: true\ndo_not_email: true\n{extra}---\n", encoding="utf-8"
    )


def _is_marked(page: Path) -> bool:
    return "do_not_email: true" in page.read_text(encoding="utf-8", errors="replace")


@pytest.mark.parametrize("trouble", ["not-utf8", "unreadable", "link-out"])
@pytest.mark.parametrize("where", ["record", "page"])
def test_one_bad_file_does_not_stop_the_copy(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, where: str, trouble: str
) -> None:
    knowledge = _knowledge(tmp_path)
    for uid in ("p000", "p001", "p002"):
        _mark_record(knowledge, uid)
    bad = (
        _records(knowledge) / "p000-contact.md"
        if where == "record"
        else knowledge / "wiki" / "p000.md"
    )
    if trouble == "not-utf8":
        bad.write_bytes(b"---\nuid: p000\nname: \xff\ndo_not_email: true\n---\n")
    elif trouble == "unreadable":
        bad.chmod(0)
    else:
        outside = tmp_path / "outside.md"
        bad.rename(outside)
        bad.symlink_to(outside)

    _copy_marks(tmp_path, knowledge)

    assert _is_marked(knowledge / "wiki" / "p001.md")
    assert _is_marked(knowledge / "wiki" / "p002.md")
    if trouble != "link-out":
        assert bad.name in caplog.text


def test_an_unchanged_store_is_copied_without_reading_it_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import models

    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    _copy_marks(tmp_path, knowledge)
    _copy_marks(tmp_path, knowledge)  # reads the one page the first run wrote
    opened: list[Any] = []
    real_record, real_page = pii.read_bounce_record, models.EntityIndex.read_page_record

    def record(path: Path) -> Any:
        opened.append(path)
        return real_record(path)

    def page(path: Path, **kwargs: Any) -> Any:
        opened.append(path)
        return real_page(path, **kwargs)

    monkeypatch.setattr(pii, "read_bounce_record", record)
    monkeypatch.setattr(models.EntityIndex, "read_page_record", page)

    _copy_marks(tmp_path, knowledge)

    assert opened == []


def test_the_copy_stops_at_the_deadline_and_a_later_run_goes_on(tmp_path: Path) -> None:
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)

    _copy_marks(tmp_path, knowledge, run_deadline=0.0)
    assert not _is_marked(knowledge / "wiki" / "p001.md")

    _copy_marks(tmp_path, knowledge)
    assert _is_marked(knowledge / "wiki" / "p001.md")


def test_every_page_of_a_uid_is_marked_and_the_rest_are_named(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    wiki = knowledge / "wiki"
    second = wiki / "other-name.md"
    second.write_text("---\nuid: p001\nname: Person One\ntype: person\n---\n", encoding="utf-8")
    (wiki / "old").mkdir()
    (wiki / "old" / "p001-kept.md").write_text(
        "---\nuid: p001\nname: Old\n---\n", encoding="utf-8"
    )
    (wiki / "p001-nameless.md").write_text("---\nuid: p001\n---\n", encoding="utf-8")
    (wiki / "p001-broken.md").write_text("---\nuid: [p001\n---\n", encoding="utf-8")

    _copy_marks(tmp_path, knowledge)

    assert _is_marked(wiki / "p001.md") and _is_marked(second)
    for name in ("old/p001-kept.md", "p001-nameless.md", "p001-broken.md"):
        assert f"{name} is not marked" in caplog.text


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("had", [[], [b"do_not_email: false"]], ids=["no-key", "false"])
def test_the_copy_writes_one_line(tmp_path: Path, newline: bytes, had: list[bytes]) -> None:
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    page = knowledge / "wiki" / "p001.md"
    head = [b"---", b"# kept", b"uid: p001", b"name: 'Person 1'  # mine", b"type: person"]
    tail = [b"---", b"", b"Notes.", b""]
    page.write_bytes(newline.join([*head, *had, *tail]))

    _copy_marks(tmp_path, knowledge)

    assert page.read_bytes() == newline.join([*head, b"do_not_email: true", *tail])


def test_a_dry_run_says_what_it_would_mark(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)

    _copy_marks(tmp_path, knowledge, dry_run=True)

    assert not _is_marked(knowledge / "wiki" / "p001.md")
    assert "would mark the page of uid p001" in caplog.text
    assert "do-not-email: marked" not in caplog.text


@pytest.mark.parametrize(
    "page, reason, surface",
    [
        ({"do_not_email": True}, "asked", "excluded"),
        ({"do_not_email": True, "do_not_email_reason": "page's"}, "page's", "wiki"),
    ],
    ids=["bare-copy", "page-with-its-own"],
)
def test_a_reader_of_the_record_keeps_the_details_of_a_mark(
    page: dict[str, Any], reason: str, surface: str
) -> None:
    record = {"do_not_email": "asked"}

    state = pii.do_not_email_state(record, page)

    assert (state.reason, state.surface) == (reason, surface)
    assert pii.do_not_email_state(None, page).surface == "wiki"


def test_a_mark_in_the_records_of_another_class_is_copied(tmp_path: Path) -> None:
    knowledge = _knowledge(tmp_path)
    config = _person_config()
    config["storage"]["routes"].append(
        {"page_type": "company", "fields": ["emails"], "to": [EXCLUDED]}
    )
    page = knowledge / "wiki" / "c001.md"
    page.write_text("---\nuid: c001\nname: Acme\ntype: company\n---\n", encoding="utf-8")
    _mark_record(knowledge, "c001")

    _copy_marks(tmp_path, knowledge, config=config)

    assert _is_marked(page)


def _refused(*_a: Any, **_k: Any) -> Any:
    raise AccessDenied("read", "vault", "not yours")


@pytest.mark.parametrize("step", ["record-read", "page-index", "page-wrapped", "page-write"])
def test_a_refusal_is_not_a_bad_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    from athenaeum import librarian, models

    knowledge = _knowledge(tmp_path)
    _marked(knowledge)

    def wrapped(path: Path, **_k: Any) -> Any:
        try:
            _refused()
        except AccessDenied as exc:
            raise models.PageReadRefusedError(path, "refused") from exc

    target, name, fake = {
        "record-read": (pii, "read_bounce_record", _refused),
        "page-index": (models.EntityIndex, "read_page_record", _refused),
        "page-wrapped": (models.EntityIndex, "read_page_record", wrapped),
        "page-write": (librarian, "write_page_text", _refused),
    }[step]
    monkeypatch.setattr(target, name, fake)

    with pytest.raises(PermissionError):
        _copy_marks(tmp_path, knowledge)


@pytest.mark.parametrize("step", ["records", "pages", "writes"])
def test_the_deadline_stops_each_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    from athenaeum import librarian, models

    knowledge = _knowledge(tmp_path)
    for uid in ("p000", "p001", "p002"):
        _mark_record(knowledge, uid)
    now = [0.0]
    monkeypatch.setattr(librarian.time, "monotonic", lambda: now[0])
    target, name = {
        "records": (pii, "read_bounce_record"),
        "pages": (models.EntityIndex, "read_page_record"),
        "writes": (librarian, "write_page_text"),
    }[step]
    real = getattr(target, name)
    calls: list[int] = []

    def slow(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        now[0] += 100.0
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, slow)
    pages = [knowledge / "wiki" / f"p{i:03d}.md" for i in range(FEW)]

    _copy_marks(tmp_path, knowledge, run_deadline=50.0)

    assert len(calls) == 1
    assert sum(map(_is_marked, pages)) == (1 if step == "writes" else 0)
    _copy_marks(tmp_path, knowledge)
    assert all(map(_is_marked, pages))


def test_a_page_that_may_not_be_written_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum import librarian

    knowledge = _knowledge(tmp_path)
    _marked(knowledge)

    def read_only(*_a: Any, **_k: Any) -> None:
        raise librarian.ReadOnlySurfaceError("read-only")

    monkeypatch.setattr(librarian, "require_writable_path", read_only)

    _copy_marks(tmp_path, knowledge)

    assert not _is_marked(knowledge / "wiki" / "p001.md")
    assert "was not copied to the page p001.md" in caplog.text


@pytest.mark.parametrize(
    "value", [b"do_not_email: >\n  false\n", b"do_not_email: |\n  false\n"]
)
def test_a_value_over_several_lines_is_left_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, value: bytes
) -> None:
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    page = knowledge / "wiki" / "p001.md"
    before = b"---\nuid: p001\nname: Person 1\ntype: person\n" + value + b"---\n"
    page.write_bytes(before)

    _copy_marks(tmp_path, knowledge)

    assert page.read_bytes() == before
    assert "was not copied to the page p001.md" in caplog.text


def test_replacing_a_false_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    page = knowledge / "wiki" / "p001.md"
    page.write_text(
        "---\nuid: p001\nname: Person 1\ntype: person\ndo_not_email: false\n---\n",
        encoding="utf-8",
    )

    _copy_marks(tmp_path, knowledge)

    assert _is_marked(page)
    assert "p001.md of uid p001 said false; replaced" in caplog.text


@pytest.mark.parametrize("where", ["record", "page"])
def test_front_matter_nested_past_reading_is_passed_over(tmp_path: Path, where: str) -> None:
    knowledge = _knowledge(tmp_path)
    for uid in ("p000", "p001"):
        _mark_record(knowledge, uid)
    bad = (
        _records(knowledge) / "p000-contact.md"
        if where == "record"
        else knowledge / "wiki" / "p000.md"
    )
    deep = "[" * 5_000 + "]" * 5_000
    bad.write_text(f"---\nuid: p000\nname: {deep}\n---\n", encoding="utf-8")

    _copy_marks(tmp_path, knowledge)

    assert _is_marked(knowledge / "wiki" / "p001.md")


def test_an_unreadable_folder_of_records_does_not_stop_the_copy(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    folder = _records(knowledge) / "shut"
    folder.mkdir()
    (folder / "x.md").write_text("---\nuid: x\n---\n", encoding="utf-8")
    folder.chmod(0)
    try:
        _copy_marks(tmp_path, knowledge)
    finally:
        folder.chmod(0o700)

    assert _is_marked(knowledge / "wiki" / "p001.md")
    assert "shut could not be read" in caplog.text


def test_a_page_mark_with_only_a_date_is_the_pages_own() -> None:
    page = {"do_not_email": True, "do_not_email_date": "2026-01-02"}

    state = pii.do_not_email_state({"do_not_email": "asked"}, page)

    assert (state.surface, state.reason) == ("wiki", None)


def test_the_record_cache_is_written_with_the_mark(tmp_path: Path) -> None:
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)

    _copy_marks(tmp_path, knowledge)

    (path,) = sorted((_cache_dir() / "contact-index").glob("*.json"))
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["format"] == 3
    assert sorted(entry[3] for entry in stored["records"].values()) == [False, False, True]


def test_the_divergence_report_names_a_mark_that_is_on_a_page_only() -> None:
    from athenaeum import do_not_email_divergence as divergence

    read = divergence.SurfaceScan(status=divergence.SurfaceStatus.READ, count=1)
    report = divergence.DoNotEmailDivergenceReport(
        wiki=read,
        excluded=read,
        marked_on_wiki_not_excluded=[divergence.DivergenceEntry(handle="p001", kind="uid")],
        marked_on_excluded_not_wiki=[],
    )

    assert "on a page only: p001." in divergence.render_report(report)


def test_a_run_over_unchanged_records_asks_no_key_source_for_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A keychain or a password manager is asked only when a record changed."""
    from athenaeum import librarian

    asked: list[str] = []

    class Source:
        def load(self) -> bytes | None:
            asked.append("load")
            return None

        def load_or_create(self) -> bytes:
            asked.append("create")
            return b"k" * 32

    monkeypatch.setattr(librarian, "key_source_from_config", lambda *_a, **_k: Source())
    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    _copy_marks(tmp_path, knowledge)
    assert asked == ["load"]  # the records were new, and none was made

    _copy_marks(tmp_path, knowledge)

    assert asked == ["load"]


def test_a_caller_denied_the_records_is_refused(tmp_path: Path) -> None:
    from athenaeum import librarian
    from tests.test_librarian_run_phases import _make_ctx

    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    config = _person_config()
    _store(tmp_path, config)
    ctx = _make_ctx(tmp_path, knowledge_root=knowledge)
    ctx.config = config

    with acting_as(access.context.serve()), access.authorizing():
        with pytest.raises(AccessDenied):
            librarian._run_do_not_email_copy_phase(ctx)


def test_a_refusal_while_walking_the_records_is_not_a_folder_passed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum.storage import wiki_dir

    knowledge = _knowledge(tmp_path)
    _marked(knowledge)
    (_records(knowledge) / "shut").mkdir()
    real = wiki_dir.os.scandir

    def scandir(path: Any = ".") -> Any:
        if str(path).endswith("shut"):
            _refused()  # a refusal carries no errno; the file system's no does
        return real(path)

    monkeypatch.setattr(wiki_dir.os, "scandir", scandir)

    with pytest.raises(AccessDenied):
        _copy_marks(tmp_path, knowledge)

    assert "passed over" not in caplog.text
