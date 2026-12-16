# SPDX-License-Identifier: Apache-2.0
"""Separate administration rights and the audited break-glass grant (athenaeum#3298).

Covers the acceptance criteria: the grant expires; reads under it log
``granted-break-glass``; the reason text never reaches the log; a non-holder is refused;
the owner sees the grant in status. Also: a grant is read-only, the four administration
rights have separate holders, and ``erase`` and ``break-glass`` default to the operator.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import access
from athenaeum.access import admin, authorization
from athenaeum.access.decision import AccessContext, decide
from athenaeum.access.policy import compile_policy
from athenaeum.access.principals import Link, Principal, PrincipalRegistry
from athenaeum.access.vocab import Channel, PrincipalKind, Reason, Right
from athenaeum.request_context import RequestContext
from athenaeum.storage import local
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME

MAIN = DEFAULT_ADAPTER_NAME
SECRET = "the-tenant-is-locked-out-and-the-board-needs-the-file"
T0 = datetime(2027, 1, 5, 9, 0, 0, tzinfo=UTC)
IDP = "https://idp.example"


def _ks(root: Path) -> Any:
    """The open store over the knowledge root, for ``status`` (it reads its own config)."""
    from athenaeum import storage

    return storage.facade_for(root, {"storage": {"history": "none"}})


def _config() -> dict[str, Any]:
    return {
        "storage": {
            "history": "none",
            "adapters": {
                "team": {
                    "backend": "memory",
                    "surface_root": "team",
                    "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": True},
                }
            },
        },
        "access": {
            "version": 2,
            "operator": "person:ada",
            "stores": {
                "main": {"location": MAIN, "audit_reads": False},
                "team": {"location": "team", "audit_reads": False},
            },
            "grants": [
                {"to": "owner", "rights": ["read", "compile"], "on": ["main", "team"]},
                {"to": "person:dana", "rights": ["read"], "on": "main"},
            ],
        },
    }


def _registry() -> PrincipalRegistry:
    people = ("ada", "bob", "cleo", "dana", "eve")
    return PrincipalRegistry(
        version=2,
        principals=tuple(Principal(id=f"person:{p}", label=p, kind="person") for p in people),
        links=tuple(Link(identity_key=(IDP, p), principal_id=f"person:{p}") for p in people),
    )


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture(autouse=True)
def _fresh_locations() -> Any:
    local._reset_store_locations()
    yield
    local._reset_store_locations()


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _authz(
    tmp_path: Path, clock: Clock, config: dict[str, Any] | None = None
) -> authorization.AccessAuthorizer:
    return authorization.AccessAuthorizer(
        config or _config(),
        tmp_path / "knowledge",
        cache_dir=tmp_path / "cache",
        principals=_registry(),
        clock=clock,
    )


def _person(name: str, *, channel: Channel = Channel.CLI) -> RequestContext:
    """A person at a local account, as a command run for them would be (not the operator)."""
    return RequestContext(
        principal=(IDP, name),
        identity_key=(IDP, name),
        kind=PrincipalKind.PERSON.value,
        channel=channel.value,
        proof="local-account",
    )


def _reader(name: str) -> RequestContext:
    return access.context.http((IDP, name), "app")


def _grant(authz: Any, tmp_path: Path, clock: Clock, **over: Any) -> admin.BreakGlassGrant:
    args: dict[str, Any] = {
        "to": "person:bob",
        "store": "team",
        "expires": "4h",
        "approver": "person:cleo",
        "reason": SECRET,
    }
    args.update(over)
    caller = args.pop("caller", access.context.cli())
    return admin.grant(authz, caller, cache_dir=tmp_path / "cache", clock=clock, **args)


def _rows(tmp_path: Path, chain: str = "main") -> list[dict[str, Any]]:
    led = local.ledger("access_decision_log", cache_dir=tmp_path / "cache", key=chain)
    return list(led.iter_reversed())[::-1]


def _tree_text(root: Path) -> str:
    return "\n".join(p.read_text(errors="replace") for p in root.rglob("*") if p.is_file())


# -- the grant -----------------------------------------------------------------------


def test_a_grant_is_read_only_expires_and_records_requester_and_approver(
    tmp_path: Path, clock: Clock
) -> None:
    authz = _authz(tmp_path, clock)
    record = _grant(authz, tmp_path, clock)
    assert (record.to, record.store, record.requester, record.approver) == (
        "person:bob",
        "team",
        "person:bob",
        "person:cleo",
    )
    assert record.proof == "declared"
    assert record.to_dict()["requester_proof"] == record.to_dict()["approver_proof"] == "declared"
    assert record.created_at == "2027-01-05T09:00:00Z"
    assert record.expires_at == "2027-01-05T13:00:00Z"
    assert record.granted_by == "person:ada"


def test_the_grant_expires(tmp_path: Path, clock: Clock) -> None:
    authz = _authz(tmp_path, clock)
    bob = _reader("bob")
    assert not authz.check(bob, "read", "team").allowed  # no grant yet is the baseline
    record = _grant(authz, tmp_path, clock, expires="1h")
    assert admin.active_for("person:bob", cache_dir=tmp_path / "cache", now=clock.now)
    assert authz.check(bob, "read", "team").allowed
    clock.now = T0 + timedelta(minutes=59, seconds=59)
    assert authz.check(bob, "read", "team").allowed
    clock.now = T0 + timedelta(
        hours=1
    )  # the instant it lapses: an expired grant authorises nothing
    assert not authz.check(bob, "read", "team").allowed
    clock.now = T0 + timedelta(days=3)
    assert not authz.check(bob, "read", "team").allowed
    assert admin.active_grants(cache_dir=tmp_path / "cache", now=clock.now) == []
    listed = admin.list_grants(
        authz, access.context.cli(), cache_dir=tmp_path / "cache", clock=clock
    )
    assert [(g.id, status) for g, status in listed] == [(record.id, "expired")]


def test_a_read_under_a_grant_logs_granted_break_glass_and_only_the_reason_ref(
    tmp_path: Path, clock: Clock
) -> None:
    authz = _authz(tmp_path, clock)
    record = _grant(authz, tmp_path, clock)
    before = len(_rows(tmp_path))
    # audit_reads is false for this store, yet a break-glass read is always written
    assert authz.check(_reader("bob"), "read", "team").allowed
    rows = _rows(tmp_path)
    assert len(rows) == before + 1
    row = rows[-1]
    assert row["right"] == "read" and row["outcome"] == "granted"
    assert row["reason"] == Reason.GRANTED_BREAK_GLASS.value == "granted-break-glass"
    assert row["grant"] == f"break-glass:{record.id}"
    assert row["reason_ref"] == record.reason_ref
    # an ordinary read of the same store by someone else, with audit_reads false, is not logged
    assert authz.check(access.context.cli(), "read", "team").allowed
    assert len(_rows(tmp_path)) == before + 1


def test_the_reason_text_never_appears_in_the_log_or_the_grant_record(
    tmp_path: Path, clock: Clock
) -> None:
    authz = _authz(tmp_path, clock)
    record = _grant(authz, tmp_path, clock)
    authz.check(_reader("bob"), "read", "team")
    log_text = (tmp_path / "cache" / "access-decisions" / "main.jsonl").read_text()
    assert SECRET not in log_text
    grants_text = (tmp_path / "cache" / "access-break-glass.json").read_text()
    assert SECRET not in grants_text and record.reason_ref in grants_text
    grant_rows = [r for r in _rows(tmp_path) if r["right"] == "break-glass"]
    assert grant_rows and grant_rows[-1]["reason_ref"] == record.reason_ref
    assert grant_rows[-1]["outcome"] == "granted"
    # the text is kept in the admin location, outside any store, and reads back by reference
    assert admin.read_reason(record.reason_ref, cache_dir=tmp_path / "cache") == SECRET
    assert SECRET not in _tree_text(tmp_path / "cache" / "access-decisions")


def test_a_grant_is_read_only(tmp_path: Path, clock: Clock) -> None:
    authz = _authz(tmp_path, clock)
    _grant(authz, tmp_path, clock)
    bob = _reader("bob")
    assert authz.check(bob, "read", "team").allowed
    for op in ("put", "pages.put", "append", "delete", "move", "answer", "erase", "config.put"):
        assert not authz.check(bob, op, "team").allowed, op
    # it covers only its own store
    assert not authz.check(bob, "read", MAIN).allowed
    # and no act, even from a local channel
    local_bob = _person("bob")
    for right in (Right.APPROVE, Right.MANAGE_POLICY, Right.MANAGE_IDENTITIES, Right.ERASE):
        assert not authz.check_act(local_bob, right, "team").allowed, right
    assert not authz.check_act(local_bob, Right.BREAK_GLASS, "team").allowed


def test_the_pure_decision_reads_a_grant_for_read_only() -> None:
    policy = compile_policy(_config()["access"])
    ctx = AccessContext(
        policy=policy,
        principal_id="person:bob",
        kind=PrincipalKind.PERSON,
        known=True,
        active=True,
        break_glass=(("team", "bg-1"),),
    )
    allowed = decide(ctx, Right.READ, "store:team")
    assert allowed.allowed and allowed.reason is Reason.GRANTED_BREAK_GLASS
    assert allowed.grant == "break-glass:bg-1"
    for right in Right:
        if right is not Right.READ:
            assert not decide(ctx, right, "store:team").allowed, right
    assert not decide(ctx, Right.READ, "store:main").allowed
    # an unknown principal is not helped by a grant
    assert not decide(replace(ctx, known=False, active=False), Right.READ, "store:team").allowed


def test_an_agent_reads_under_its_persons_grant_and_http_carries_it(
    tmp_path: Path, clock: Clock
) -> None:
    authz = _authz(tmp_path, clock)
    _grant(authz, tmp_path, clock)
    assert authz.check(
        access.context.http((IDP, "bob"), "app", verified=True), "read", "team"
    ).allowed
    assert not authz.check(_reader("eve"), "read", "team").allowed


def test_revoke_ends_a_grant_at_once(tmp_path: Path, clock: Clock) -> None:
    authz = _authz(tmp_path, clock)
    record = _grant(authz, tmp_path, clock)
    assert authz.check(_reader("bob"), "read", "team").allowed
    ended = admin.revoke(
        authz, access.context.cli(), record.id, cache_dir=tmp_path / "cache", clock=clock
    )
    assert ended.revoked_at == "2027-01-05T09:00:00Z"
    assert not authz.check(_reader("bob"), "read", "team").allowed
    with pytest.raises(admin.AdminRefused):
        admin.revoke(authz, access.context.cli(), "bg-nope", cache_dir=tmp_path / "cache")


# -- who may -------------------------------------------------------------------------


def test_a_non_holder_is_refused_and_nothing_is_written(tmp_path: Path, clock: Clock) -> None:
    authz = _authz(tmp_path, clock)
    record = _grant(authz, tmp_path, clock)
    stranger = _person("eve")
    with pytest.raises(admin.AdminRefused) as caught:
        _grant(authz, tmp_path, clock, caller=stranger, to="person:eve")
    assert caught.value.message == "not-permitted"
    # the refusal is the same whether or not the store exists
    with pytest.raises(admin.AdminRefused) as unknown:
        _grant(authz, tmp_path, clock, caller=stranger, store="no-such-store")
    assert unknown.value.message == "not-permitted"
    with pytest.raises(admin.AdminRefused):
        admin.revoke(authz, stranger, record.id, cache_dir=tmp_path / "cache")
    with pytest.raises(admin.AdminRefused):
        admin.list_grants(authz, stranger, cache_dir=tmp_path / "cache")
    assert [g.id for g in admin.active_grants(cache_dir=tmp_path / "cache", now=clock.now)] == [
        record.id
    ]
    denied = [
        r for r in _rows(tmp_path) if r["right"] == "break-glass" and r["outcome"] == "denied"
    ]
    assert len(denied) >= 4


def test_a_grant_cannot_be_made_over_http(tmp_path: Path, clock: Clock) -> None:
    authz = _authz(tmp_path, clock)
    over_http = RequestContext(
        principal=(IDP, "ada"),
        identity_key=(IDP, "ada"),
        kind="person",
        channel=Channel.HTTP.value,
        proof="token-verified",
    )
    with pytest.raises(admin.AdminRefused):
        _grant(authz, tmp_path, clock, caller=over_http)
    assert admin.active_grants(cache_dir=tmp_path / "cache", now=clock.now) == []


def test_erase_and_break_glass_default_to_the_operator(tmp_path: Path, clock: Clock) -> None:
    authz = _authz(tmp_path, clock)
    operator = access.context.cli()
    for right in (Right.ERASE, Right.BREAK_GLASS):
        assert authz.check_act(operator, right, "team").allowed, right
        assert not authz.check_act(_person("bob"), right, "team").allowed, right
    # manage-policy and manage-identities keep today's holders: whoever a grant names
    for right in (Right.MANAGE_POLICY, Right.MANAGE_IDENTITIES):
        assert not authz.check_act(operator, right, "team").allowed, right


def test_the_four_administration_rights_have_separate_holders(tmp_path: Path, clock: Clock) -> None:
    config = _config()
    config["access"]["grants"] += [
        {"to": "person:bob", "rights": ["manage-policy"], "on": "team"},
        {"to": "person:cleo", "rights": ["manage-identities"], "on": "team"},
        {"to": "person:eve", "rights": ["break-glass"], "on": "team"},
    ]
    authz = _authz(tmp_path, clock, config)
    holders = {
        Right.MANAGE_POLICY: "bob",
        Right.MANAGE_IDENTITIES: "cleo",
        Right.BREAK_GLASS: "eve",
    }
    people = ("bob", "cleo", "eve", "dana")
    for right, holder in holders.items():
        for name in people:
            allowed = authz.check_act(_person(name), right, "team").allowed
            assert allowed is (name == holder), (right, name)
    # naming a break-glass holder replaces the operator's default; erase is still the operator's
    assert not authz.check_act(access.context.cli(), Right.BREAK_GLASS, "team").allowed
    assert authz.check_act(access.context.cli(), Right.ERASE, "team").allowed
    assert not authz.check_act(_person("eve"), Right.ERASE, "team").allowed
    # and the named holder, not the operator, can now grant
    record = _grant(authz, tmp_path, clock, caller=_person("eve"))
    assert record.granted_by == "person:eve"
    with pytest.raises(admin.AdminRefused):
        _grant(authz, tmp_path, clock)


def test_a_single_user_install_has_no_store_to_grant_on(tmp_path: Path, clock: Clock) -> None:
    authz = authorization.AccessAuthorizer(
        {"storage": {"history": "none"}},
        tmp_path / "knowledge",
        cache_dir=tmp_path / "cache",
        clock=clock,
    )
    with pytest.raises(admin.AdminRefused, match="unknown store"):
        _grant(authz, tmp_path, clock)
    assert authz.check(access.context.cli(), "read", MAIN).allowed  # today's answers stand


def test_validation(tmp_path: Path, clock: Clock) -> None:
    authz = _authz(tmp_path, clock)
    for over in (
        {"store": "no-such-store"},
        {"to": "bob"},
        {"approver": ""},
        {"expires": "0"},
        {"expires": "soon"},
        {"reason": "   "},
    ):
        with pytest.raises(admin.AdminRefused):
            _grant(authz, tmp_path, clock, **over)
    assert admin.active_grants(cache_dir=tmp_path / "cache", now=clock.now) == []


# -- the owner sees it ----------------------------------------------------------------


def test_the_owner_sees_the_grant_in_status(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.status import format_status, status

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    authz = _authz(tmp_path, clock)
    now = datetime.now(UTC)
    record = admin.grant(
        authz,
        access.context.cli(),
        to="person:bob",
        store="team",
        expires="1h",
        approver="person:cleo",
        reason=SECRET,
        cache_dir=tmp_path / "cache",
        clock=lambda: now,
    )
    info = status(_ks(root))
    assert [g["id"] for g in info["break_glass_grants"]] == [record.id]
    text = format_status(info)
    assert "Break-glass grants in force:" in text
    assert record.id in text and "person:bob" in text and "team" in text
    assert SECRET not in text and SECRET not in json.dumps(info, default=str)
    admin.revoke(authz, access.context.cli(), record.id, cache_dir=tmp_path / "cache")
    assert status(_ks(root))["break_glass_grants"] == []
    assert "Break-glass" not in format_status(status(_ks(root)))


# -- the command line -----------------------------------------------------------------


def _cli(argv: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> int:
    from athenaeum.cli import main

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    return main(argv)


def test_the_cli_grants_lists_and_revokes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    config = _config()
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config))
    reason = tmp_path / "reason.txt"
    reason.write_text(SECRET)
    common = ["--path", str(root)]
    code = _cli(
        [
            "access", "break-glass", "grant", "--to", "person:bob", "--store", "team",
            "--expires", "2h", "--approver", "person:cleo", "--reason-file", str(reason),
            "--json", *common,
        ],
        monkeypatch,
        tmp_path,
    )  # fmt: skip
    out = capsys.readouterr().out
    assert code == 0
    created = json.loads(out)
    assert created["to"] == "person:bob" and SECRET not in out
    assert _cli(["access", "break-glass", "list", "--json", *common], monkeypatch, tmp_path) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [(g["id"], g["status"]) for g in listed] == [(created["id"], "active")]
    assert _cli(["access", "break-glass", "list", *common], monkeypatch, tmp_path) == 0
    assert "active" in capsys.readouterr().out
    assert (
        _cli(["access", "break-glass", "revoke", created["id"], *common], monkeypatch, tmp_path)
        == 0
    )
    capsys.readouterr()
    assert _cli(["access", "break-glass", "list", "--json", *common], monkeypatch, tmp_path) == 0
    assert json.loads(capsys.readouterr().out)[0]["status"] == "revoked"
    assert SECRET not in _tree_text(tmp_path / "cache" / "access-decisions")


def test_the_cli_refuses_a_bad_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(_config()))
    reason = tmp_path / "reason.txt"
    reason.write_text(SECRET)
    base = [
        "access", "break-glass", "grant", "--to", "person:bob", "--expires", "2h",
        "--approver", "person:cleo", "--path", str(root),
    ]  # fmt: skip
    assert (
        _cli([*base, "--store", "nope", "--reason-file", str(reason)], monkeypatch, tmp_path) == 1
    )
    assert "not-permitted" in capsys.readouterr().err  # an unknown store reads as a denial
    missing = str(tmp_path / "absent.txt")
    assert _cli([*base, "--store", "team", "--reason-file", missing], monkeypatch, tmp_path) == 2
    capsys.readouterr()
    # an unreadable athenaeum.yaml refuses the act rather than reading as a single-user install
    (root / "athenaeum.yaml").write_text("access: [unterminated")
    assert (
        _cli([*base, "--store", "team", "--reason-file", str(reason)], monkeypatch, tmp_path) == 1
    )
    assert "not-permitted" in capsys.readouterr().err


# -- review fixes ---------------------------------------------------------------------


def test_the_cli_revoke_honours_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(_config()))
    reason = tmp_path / "reason.txt"
    reason.write_text(SECRET)
    common = ["--path", str(root)]
    argv = ["access", "break-glass", "grant", "--to", "service:bot", "--store", "team"]
    argv += ["--expires", "1h", "--approver", "person:cleo", "--reason-file", str(reason)]
    assert _cli([*argv, "--json", *common], monkeypatch, tmp_path) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["to"] == "service:bot"  # service:<id> is accepted, as the help says
    revoke = ["access", "break-glass", "revoke", created["id"], "--json", *common]
    assert _cli(revoke, monkeypatch, tmp_path) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["id"] == created["id"] and out["revoked_at"]


def test_a_grant_lasts_at_most_thirty_days(tmp_path: Path, clock: Clock) -> None:
    authz = _authz(tmp_path, clock)
    longest = _grant(authz, tmp_path, clock, expires=f"{admin.MAX_GRANT_SECONDS}")
    assert longest.expires_at == "2027-02-04T09:00:00Z"
    for bad in ("31d", "721h", "9" * 400 + "d", "1e999", "0", "-5", "0s", 10**30):
        with pytest.raises(admin.AdminRefused):
            _grant(authz, tmp_path, clock, expires=bad)
    assert len(admin.active_grants(cache_dir=tmp_path / "cache", now=clock.now)) == 1


def test_a_rejected_request_logs_no_granted_row(tmp_path: Path, clock: Clock) -> None:
    authz = _authz(tmp_path, clock)
    bad_requests = (
        {"to": "bob"},
        {"approver": "nobody"},
        {"expires": "31d"},
        {"expires": "soon"},
        {"reason": " "},
    )
    for over in bad_requests:
        with pytest.raises(admin.AdminRefused):
            _grant(authz, tmp_path, clock, **over)
    # an unknown store is denied (an unknown store and a non-holder read the same)
    with pytest.raises(admin.AdminRefused) as unknown:
        _grant(authz, tmp_path, clock, store="no-such-store")
    assert unknown.value.message == "not-permitted"
    rows = [r for r in _rows(tmp_path) if r["right"] == "break-glass"]
    assert [r["outcome"] for r in rows] == ["denied"]
    # a single-user install has no store: refused before any act row is written
    single = authorization.AccessAuthorizer(
        {"storage": {"history": "none"}},
        tmp_path / "k2",
        cache_dir=tmp_path / "cache2",
        clock=clock,
    )
    with pytest.raises(admin.AdminRefused):
        admin.grant(
            single,
            access.context.cli(),
            to="person:bob",
            store="team",
            expires="1h",
            approver="person:cleo",
            reason="x",
            cache_dir=tmp_path / "cache2",
            clock=clock,
        )
    assert not (tmp_path / "cache2" / "access-decisions").exists()


def test_the_break_glass_status_field_is_local_only() -> None:
    """Only the local ``athenaeum status`` command reaches :func:`athenaeum.status.status`."""
    import re

    src = Path(access.__file__).resolve().parent.parent
    importers: set[str] = set()
    carriers: set[str] = set()
    for path in src.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(src))
        if re.search(
            r"from athenaeum\.status import[^\n]*\bstatus\b"
            r"|import athenaeum\.status|from athenaeum import status",
            text,
        ):
            importers.add(rel)
        if "break_glass_grants" in text:
            carriers.add(rel)
    assert importers == {"_cmd_lifecycle.py"}
    assert carriers == {"status.py"}
