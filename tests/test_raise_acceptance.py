# SPDX-License-Identifier: Apache-2.0
"""Raise S7a: accept a raised page, asking every time (athenaeum#2939)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import raise_acceptance as ra
from athenaeum import storage
from athenaeum.raise_acceptance import (
    run_checks,
    submit_raise,
)
from athenaeum.raise_acceptance_ledger import (
    disposition_of,
    iter_rows,
    record_acceptance,
)
from athenaeum.raise_messages import KIND_RAISE, RaiseMessage, render_message
from athenaeum.raise_projection import (
    Projection,
    derived_uid,
    payload_hash,
    render,
)
from athenaeum.store_decisions import (
    StoreDecisionRefused,
    collect_store_decisions,
    load_queue,
)

ISS = "https://git.example.net"
PROPOSER = {"iss": ISS, "sub": "1203"}
STRANGER = {"iss": ISS, "sub": "9999"}
COMPILER = {"iss": ISS, "sub": "compiler"}
ORIGIN = "st_f2n6rb5hjc3t"
TARGET = "st_q7m2xk4vwz5d"
RID = "rs_k3v7t2hq4m4xw7pd5n6b"
MID = "rm_7d2c5w4kq4t3h6vx5pnb"
BODY = "Every employee files a PTO usage report by 31 December.\n\nSecond paragraph.\n"
PAGE = {
    "type": "principle",
    "name": "Year-end PTO usage report",
    "description": "Every employee files a PTO report.",
    "aliases": [],
    "tags": ["policy"],
}
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.net",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.net",
}


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)


def _declare(root: Path, **over: Any) -> None:
    decl: dict[str, Any] = {
        "version": 2,
        "store_id": TARGET,
        "roles": {
            "writers": {"rights": ["read", "propose"], "members": [PROPOSER]},
            "owners": {"rights": ["read", "compile", "answer"], "members": [COMPILER]},
        },
    }
    decl.update(over)
    (root / "_store").mkdir(parents=True, exist_ok=True)
    (root / "_store" / "access.yaml").write_text(yaml.safe_dump(decl), encoding="utf-8")


class Env:
    def __init__(self, tmp: Path) -> None:
        self.kr = tmp / "knowledge"
        self.root = tmp / "knowledge" / "target"
        self.cache = tmp / "cache"
        self.root.mkdir(parents=True)
        self.cache.mkdir()
        _declare(self.root)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "seed"], check=True)

    @property
    def store(self) -> Any:
        """The install's store: its ledgers hold the acceptance ledger (athenaeum#3660)."""
        return storage.facade_for(self.kr)


    def msg(self, **over: Any) -> dict[str, Any]:
        page = dict(over.pop("page", PAGE))
        body = over.pop("body", BODY)
        fields: dict[str, Any] = dict(
            kind=KIND_RAISE,
            message_id=MID,
            origin=ORIGIN,
            target=TARGET,
            proposer=PROPOSER,
            sent_at="2026-11-18T09:30:00Z",
            raise_id=RID,
            seq=1,
            via="proposer",
            page=page,
            body=body,
        )
        fields["content_hash"] = payload_hash(render(Projection(meta=dict(page), body=body)))
        fields.update(over)
        return json.loads(render_message(RaiseMessage(**fields)))

    def submit(self, record: object, location: str = "install_raw") -> ra.Outcome:
        return submit_raise(
            self.store,
            record,
            target_store_id=TARGET,
            mounts={TARGET: self.root}, asserter=COMPILER,
            store=self.store,
            location=location,
        )

    def copy_path(self) -> Path:
        hits = list(self.root.glob(f"{derived_uid(TARGET, RID)}*.md"))
        assert len(hits) == 1
        return hits[0]


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def _reasons(env: Env) -> list[str | None]:
    return [r.reason for r in iter_rows(env.store)]


def _kinds(env: Env) -> list[str]:
    return [r["kind"] for r in load_queue(env.store, TARGET)]


# AC1 -- the rule checks run first ------------------------------------------


def test_ac1_passing_message_runs_every_check_and_asks(env: Env) -> None:
    msg, reason = run_checks(
        env.msg(), target_store_id=TARGET, target_root=env.root, store=env.store
    )
    assert msg is not None and reason is None
    out = env.submit(env.msg())
    assert out.status == "asked" and out.decision is not None
    assert _kinds(env) == ["raise"]
    # nothing was written to the store before anyone answered
    assert not list(env.root.glob("*.md"))


@pytest.mark.parametrize(
    "record, reason",
    [
        ("not a mapping", "unparseable"),
        ({"record": "raise"}, "unparseable"),
    ],
)
def test_ac1_unparseable_is_raised_as_a_decision(env: Env, record: object, reason: str) -> None:
    out = env.submit(record)
    assert (out.status, out.reason) == ("held", reason)
    assert _kinds(env) == ["raise_held"]
    assert load_queue(env.store, TARGET)[0]["detail"]["reason"] == reason


def test_ac1_target_must_be_this_store(env: Env) -> None:
    out = env.submit(env.msg(target="st_zzzzzzzzzzzz"))
    assert out.reason == "target_mismatch"
    assert _reasons(env) == ["target_mismatch"]
    assert _kinds(env) == ["raise_held"]


def test_ac1_proposer_must_hold_propose_or_compile(env: Env) -> None:
    out = env.submit(env.msg(proposer=STRANGER))
    assert out.reason == "proposer_lacks_right"
    assert _reasons(env) == ["proposer_lacks_right"]
    assert _kinds(env) == ["raise_held"]
    # a reader alone is not enough
    _declare(
        env.root,
        roles={
            "readers": {"rights": ["read"], "members": [PROPOSER]},
            "owners": {"rights": ["read", "compile", "answer"], "members": [COMPILER]},
        },
    )
    assert env.submit(env.msg(message_id="rm_aaaaaaaaaaaaaaaaaaaa")).reason == (
        "proposer_lacks_right"
    )


def test_ac1_compile_alone_suffices(env: Env) -> None:
    assert env.submit(env.msg(proposer=COMPILER)).status == "asked"


def test_ac1_no_declaration_fails_closed(env: Env) -> None:
    (env.root / "_store" / "access.yaml").unlink()
    # the check fails and is recorded; nobody holds compile here, so no decision is filed
    with pytest.raises(StoreDecisionRefused):
        env.submit(env.msg())
    assert _reasons(env) == ["proposer_lacks_right"]
    assert _kinds(env) == []


@pytest.mark.parametrize(
    "body",
    ["See [[some-page]] for more.\n", "See [the page](other-page.md).\n"],
)
def test_ac1_payload_with_a_link_fails(env: Env, body: str) -> None:
    out = env.submit(env.msg(body=body))
    assert out.reason == "payload_has_link"
    assert _kinds(env) == ["raise_held"]


def test_ac1_payload_with_no_type_or_name_fails(env: Env) -> None:
    no_type = {k: v for k, v in PAGE.items() if k != "type"}
    assert env.submit(env.msg(page=no_type)).reason == "page_invalid"
    blank_name = dict(PAGE, name="  ")
    assert (
        env.submit(env.msg(page=blank_name, message_id="rm_aaaaaaaaaaaaaaaaaaaa")).reason
        == "page_invalid"
    )


def test_ac1_content_hash_must_match(env: Env) -> None:
    out = env.submit(env.msg(content_hash="sha256:" + "0" * 64))
    assert out.reason == "hash_mismatch"
    assert _reasons(env) == ["hash_mismatch"]


def test_ac1_rejected_raise_id_fails(env: Env) -> None:
    record_acceptance(
        env.store,
        disposition="rejected",
        reason="declined",
        kind=KIND_RAISE,
        raise_id=RID,
        message_id="rm_bbbbbbbbbbbbbbbbbbbb",
        seq=1,
        origin=ORIGIN,
        target=TARGET,
        proposer=PROPOSER,
        location="install_raw",
    )
    out = env.submit(env.msg())
    assert (out.status, out.reason) == ("dropped", "already_rejected")
    assert _kinds(env) == []  # dropped by rule: no decision is raised


def test_ac1_duplicate_is_recorded_and_not_raised(env: Env) -> None:
    first = env.submit(env.msg())
    again = env.submit(env.msg())
    assert (again.status, again.reason) == ("duplicate", "duplicate")
    assert _kinds(env) == ["raise"]  # no second decision
    assert _reasons(env)[-1] == "duplicate"
    # the duplicate row does not replace the first delivery's disposition
    current = disposition_of(env.store, MID)
    assert current is not None and current.reason is None
    assert first.status == "asked"


def test_ac1_checks_run_before_anyone_is_asked(env: Env) -> None:
    for bad in (env.msg(proposer=STRANGER), env.msg(target="st_zzzzzzzzzzzz")):
        env.submit(bad)
    assert "raise" not in _kinds(env)


# AC2 -- a raise that passes becomes a decision showing the payload ---------


def test_ac2_decision_shows_the_payload(env: Env) -> None:
    env.submit(env.msg())
    rec = load_queue(env.store, TARGET)[0]
    assert rec["kind"] == "raise" and rec["disposition"] == "pending"
    assert PAGE["name"] in rec["question"]
    assert "31 December" in rec["question"]
    assert "Second paragraph." in rec["question"]
    assert rec["detail"]["message"]["raise_id"] == RID


def test_ac2_decision_is_listed_for_an_owner_who_may_answer(env: Env) -> None:
    env.submit(env.msg())
    items = collect_store_decisions(
        env.store,
        {"owner": {"asserter": COMPILER}},
        COMPILER,
        mounts={TARGET: env.root},
    )
    assert [i["payload"]["kind"] for i in items] == ["raise"]
    assert items[0]["payload"]["detail"]["message"]["body"] == BODY


# Counter-example: a taken uid is never overwritten --------------------


@pytest.mark.parametrize("carries", [None, "rs_zzzzzzzzzzzzzzzzzzzz"])
def test_ac4_taken_uid_is_never_overwritten_the_raise_is_held(
    env: Env, carries: str | None
) -> None:
    uid = derived_uid(TARGET, RID)
    other = env.root / f"{uid}-someone-elses-page.md"
    meta: dict[str, Any] = {"uid": uid, "type": "note", "name": "Someone else's page"}
    if carries is not None:
        meta["sources"] = [f"raise:{carries}"]
        meta["raised_from"] = {
            "v": 1, "raise_id": carries, "origin": ORIGIN, "proposer": PROPOSER,
            "via": "proposer", "content_hash": "sha256:" + "ab" * 32,
            "raised_on": "2026-11-01", "seq": 1,
        }
    original = "---\n" + yaml.safe_dump(meta, sort_keys=False) + "---\nOriginal body.\n"
    other.write_text(original, encoding="utf-8")

    out = env.submit(env.msg())  # held at submit
    assert (out.status, out.reason) == ("held", "uid_taken")
    assert other.read_text(encoding="utf-8") == original
    assert _kinds(env) == ["raise_held"]
    assert _reasons(env) == ["uid_taken"]


# The compiling member's own relevance policy is never applied ---------------


def test_module_does_not_import_the_relevance_policy() -> None:
    import ast

    tree = ast.parse(Path(ra.__file__).read_text(encoding="utf-8"))
    imported = {
        n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module
    } | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert "athenaeum.relevance_policy" not in imported


# Out-of-scope guard ---------------------------------------------------------


def test_no_precedence_is_assigned_to_a_raised_copy() -> None:
    import ast

    tree = ast.parse(Path(ra.__file__).read_text(encoding="utf-8"))
    imported = {
        n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module
    }
    assert "athenaeum.precedence" not in imported


# Additive helpers -----------------------------------------------------------


def test_resolved_decision_is_no_longer_pending(env: Env) -> None:
    from athenaeum.store_decisions import resolve_decision

    out = env.submit(env.msg())
    did = out.decision["id"]  # type: ignore[index]
    resolve_decision(env.store, store_id=TARGET, decision_id=did, disposition="accepted")
    (rec,) = load_queue(env.store, TARGET)
    assert rec["disposition"] == "accepted" and "resolves" not in rec
    with pytest.raises(ValueError):
        resolve_decision(env.store, store_id=TARGET, decision_id=did, disposition="pending")


def test_has_link() -> None:
    from athenaeum.raise_projection import has_link

    assert has_link("see [[page]]") and has_link("[x](a.md)")
    assert not has_link("plain text") and not has_link("[x](https://example.net)")


# -- S7b: rejection and holds (athenaeum#3002) ---------------------------------

from athenaeum.raise_acceptance_ledger import find_rejection, is_rejected  # noqa: E402
from athenaeum.store_decisions import answers_for, resolve_decision  # noqa: E402

RID2_MID = "rm_cccccccccccccccccccc"
MID3 = "rm_dddddddddddddddddddd"


def _supersede(env: Env, mid: str, seq: int) -> dict[str, Any]:
    from athenaeum.raise_messages import KIND_SUPERSEDE

    page = {**PAGE, "name": "Changed name"}
    h = payload_hash(render(Projection(meta=dict(page), body=BODY)))
    return json.loads(
        render_message(
            RaiseMessage(
                kind=KIND_SUPERSEDE, message_id=mid, origin=ORIGIN, target=TARGET,
                proposer=PROPOSER, sent_at="2026-11-19T09:30:00Z", raise_id=RID, seq=seq,
                via="proposer", page=page, body=BODY, content_hash=h,
            )
        )
    )


def _reject(env: Env, decision_id: str, reason: str = "declined") -> None:
    """Settle a waiting raise as rejected, the state the drop rule reads.

    Records the ``rejected`` row for the waiting message and resolves its decision:
    nothing in the package answers a decision this way.
    """
    (rec,) = [r for r in load_queue(env.store, TARGET) if r["id"] == decision_id]
    detail = rec["detail"]
    msg = detail["message"]
    record_acceptance(
        env.store, disposition="rejected", reason=reason, kind=msg["record"],
        raise_id=msg["raise_id"], message_id=msg["message_id"], seq=msg["seq"],
        origin=msg["origin"], target=TARGET, proposer=msg["proposer"],
        location=detail["location"],
    )
    resolve_decision(env.store, store_id=TARGET, decision_id=decision_id, disposition="rejected")


def test_s7b_ac1_a_rejected_message_is_recorded_with_its_reason(env: Env) -> None:
    out = env.submit(env.msg())
    _reject(env, out.decision["id"], "store_refuses")  # type: ignore[index]
    row = find_rejection(env.store, RID)
    assert row is not None and row.reason == "store_refuses" and row.message_id == MID
    assert is_rejected(env.store, RID)
    assert load_queue(env.store, TARGET)[0]["disposition"] == "rejected"
    assert not list(env.root.glob(f"{derived_uid(TARGET, RID)}*.md"))


def test_s7b_ac2_later_message_for_a_rejected_raise_is_dropped_and_recorded(env: Env) -> None:
    out = env.submit(env.msg())
    _reject(env, out.decision["id"])  # type: ignore[index]
    before = len(load_queue(env.store, TARGET))
    later = _supersede(env, RID2_MID, 2)
    dropped = env.submit(later)
    assert (dropped.status, dropped.reason) == ("dropped", "already_rejected")
    assert len(load_queue(env.store, TARGET)) == before  # no decision raised
    row = disposition_of(env.store, RID2_MID)
    assert row is not None and row.disposition == "rejected" and row.reason == "already_rejected"


def test_s7b_ac2_any_kind_is_dropped(env: Env) -> None:
    out = env.submit(env.msg())
    _reject(env, out.decision["id"])  # type: ignore[index]
    from athenaeum.raise_messages import KIND_RETRACT

    retract = json.loads(
        render_message(
            RaiseMessage(
                kind=KIND_RETRACT, message_id=RID2_MID, origin=ORIGIN, target=TARGET,
                proposer=PROPOSER, sent_at="2026-11-19T09:30:00Z", raise_id=RID, seq=2,
                via="proposer",
                reason="withdrawn",
            )
        )
    )
    dropped = env.submit(retract)
    assert dropped.status == "dropped"
    row = disposition_of(env.store, RID2_MID)
    assert row is not None and row.kind == "retract" and row.reason == "already_rejected"
    assert len(load_queue(env.store, TARGET)) == 1


def test_s7b_ac3_taken_uid_hold_names_uid_reason_and_waiting_message(env: Env) -> None:
    uid = derived_uid(TARGET, RID)
    other = env.root / f"{uid}-mine.md"
    original = "---\nuid: x\ntype: note\nname: Mine\n---\nKeep me.\n"
    other.write_text(original, encoding="utf-8")
    out = env.submit(env.msg())
    rec = load_queue(env.store, TARGET)[0]
    assert rec["kind"] == "raise_held"
    assert rec["detail"]["uid"] == uid and rec["detail"]["reason"] == "uid_taken"
    assert rec["detail"]["message"]["message_id"] == MID
    assert uid in rec["question"]
    assert other.read_text(encoding="utf-8") == original
    assert answers_for(rec) == ("accept", "reject")
    assert out.status == "held"


def test_s7b_ac4_duplicate_is_recorded_only(env: Env) -> None:
    env.submit(env.msg())
    again = env.submit(env.msg())
    assert again.status == "duplicate" and again.decision is None
    assert _kinds(env) == ["raise"]


def test_s7b_ac5_held_not_rejected_raise_is_not_dropped(env: Env) -> None:
    first = env.submit(env.msg(content_hash="sha256:" + "0" * 64))
    assert first.status == "held" and not is_rejected(env.store, RID)
    later = env.msg(message_id=RID2_MID)  # a raise is always seq 1
    out = env.submit(later)
    assert out.status == "asked"  # processed, not dropped
    assert disposition_of(env.store, RID2_MID).disposition == "held"  # type: ignore[union-attr]


def test_s7b_ac6_each_message_ends_in_exactly_one_disposition(env: Env) -> None:
    a = env.submit(env.msg())
    _reject(env, a.decision["id"])  # type: ignore[index]
    env.submit(_supersede(env, MID3, 3))  # dropped
    for mid in (MID, MID3):
        row = disposition_of(env.store, mid)
        assert row is not None and row.disposition == "rejected", mid
    assert {r["disposition"] for r in load_queue(env.store, TARGET)} == {"rejected"}

