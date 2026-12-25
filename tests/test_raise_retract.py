# SPDX-License-Identifier: Apache-2.0
"""Raise S11: apply a retract in the target (athenaeum#3003)."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import raise_retract as rr
from athenaeum import storage
from athenaeum import store_intake_dispatch as sid
from athenaeum.models import parse_frontmatter, render_frontmatter, slugify
from athenaeum.raise_acceptance import Outcome, submit_raise
from athenaeum.raise_acceptance_ledger import (
    DISPOSITION_ACCEPTED,
    disposition_of,
    is_rejected,
    record_acceptance,
)
from athenaeum.raise_messages import (
    KIND_RAISE,
    KIND_RETRACT,
    RaiseMessage,
    parse_message,
    render_message,
)
from athenaeum.raise_projection import (
    PROJECTED_KEYS,
    Projection,
    derived_uid,
    payload_hash,
    render,
)
from athenaeum.raise_provenance import RAISED_FROM_VERSION, raise_source_ref
from athenaeum.store_decisions import load_queue, resolve_decision
from tests.store_support import queue_store
from tests.test_store_intake_dispatch import Kb

ISS = "https://git.example.net"
PROPOSER = {"iss": ISS, "sub": "1203"}
COMPILER = {"iss": ISS, "sub": "compiler"}
ORIGIN = "st_f2n6rb5hjc3t"
TARGET = "st_q7m2xk4vwz5d"
RID = "rs_k3v7t2hq4m4xw7pd5n6b"
RID2 = "rs_p4n6b2x5w7d3k3v7t2hq"
BODY = "## Rule\n\nEvery employee files a PTO usage report by 31 December.\n\n## Notes\n\nFirst.\n"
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


def _mid(n: int) -> str:
    return "rm_" + "abcdefghij"[n] * 20


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)


def _reject(env: Env, raise_id: str) -> None:
    record_acceptance(
        env.store, disposition="rejected", reason="declined", kind=KIND_RAISE,
        raise_id=raise_id, message_id=_mid(6), seq=1, origin=ORIGIN, target=TARGET,
        proposer=PROPOSER, location="install_raw",
    )


def _accept(queue: Any, root: Path, store: Any, decision_id: str) -> None:
    """Leave the state an accepted raise leaves: the copy, its commit and its ledger row.

    Nothing in the package accepts a raise (athenaeum#3866), so the test builds the copy at
    the derived uid, committed with the ``Athenaeum-Raise`` line, for the retract to act on.
    """
    (rec,) = [r for r in load_queue(queue, TARGET) if r["id"] == decision_id]
    msg = parse_message(rec["detail"]["message"])
    assert isinstance(msg, RaiseMessage) and msg.page is not None
    assert msg.raise_id is not None and msg.seq is not None
    uid = derived_uid(TARGET, msg.raise_id)
    body = msg.body or ""
    meta: dict[str, Any] = {"uid": uid}
    for key in PROJECTED_KEYS:
        if key in msg.page:
            meta[key] = msg.page[key]
    meta["sources"] = [raise_source_ref(msg.raise_id)]
    meta["raised_from"] = {
        "v": RAISED_FROM_VERSION,
        "raise_id": msg.raise_id,
        "origin": msg.origin,
        "proposer": {"iss": msg.proposer["iss"], "sub": msg.proposer["sub"]},
        "via": msg.via,
        "content_hash": payload_hash(render(Projection(meta=dict(msg.page), body=body))),
        "raised_on": date.fromisoformat(msg.sent_at[:10]),
        "seq": msg.seq,
        "watch": "active",
    }
    path = root / f"{uid}-{slugify(str(msg.page['name']))}.md"
    path.write_text(render_frontmatter(meta) + body, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-qm",
         f"Accept a raised page ({uid})\n\nAthenaeum-Raise: {msg.raise_id} seq={msg.seq}\n"],
        check=True,
    )
    blob = subprocess.run(
        ["git", "-C", str(root), "hash-object", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    record_acceptance(
        store, disposition=DISPOSITION_ACCEPTED, kind=KIND_RAISE, raise_id=msg.raise_id,
        message_id=msg.message_id, seq=msg.seq, origin=msg.origin, target=TARGET,
        proposer=msg.proposer, location=str(rec["detail"].get("location", "")),
        payload_hash=msg.content_hash, blob_id=blob,
    )
    resolve_decision(queue, store_id=TARGET, decision_id=decision_id, disposition="accepted")


class Env:
    def __init__(self, tmp: Path) -> None:
        self.kr = tmp / "knowledge"
        self.root = tmp / "knowledge" / "target"
        self.cache = tmp / "cache"
        self.root.mkdir(parents=True)
        self.cache.mkdir()
        (self.root / "_store").mkdir()
        decl = {
            "version": 2,
            "store_id": TARGET,
            "roles": {
                "writers": {"rights": ["read", "propose"], "members": [PROPOSER]},
                "owners": {"rights": ["read", "compile", "answer"], "members": [COMPILER]},
            },
        }
        (self.root / "_store" / "access.yaml").write_text(yaml.safe_dump(decl), encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "seed"], check=True)

    @property
    def store(self) -> Any:
        """The install's store: its ledgers hold the acceptance ledger (athenaeum#3660)."""
        return storage.facade_for(self.kr)

    def msg(self, kind: str = KIND_RAISE, **over: Any) -> dict[str, Any]:
        page = dict(over.pop("page", PAGE))
        body = over.pop("body", BODY)
        fields: dict[str, Any] = dict(
            kind=kind,
            message_id=_mid(0),
            origin=ORIGIN,
            target=TARGET,
            proposer=PROPOSER,
            sent_at="2026-11-18T09:30:00Z",
            raise_id=RID,
            seq=1,
            via="proposer",
            page=page,
            body=body,
            content_hash=payload_hash(render(Projection(meta=dict(page), body=body))),
        )
        fields.update(over)
        return json.loads(render_message(RaiseMessage(**fields)))

    def raise_and_accept(self, raise_id: str = RID, mid: str | None = None) -> None:
        out = submit_raise(
            self.store, self.msg(raise_id=raise_id, message_id=mid or _mid(0)),
            target_store_id=TARGET, mounts={TARGET: self.root}, asserter=COMPILER, store=self.store,
            location="install_raw",
        )
        assert out.status == "asked", out
        _accept(self.store, self.root, self.store, out.decision["id"])  # type: ignore[index]

    def copy_path(self, raise_id: str = RID) -> Path:
        hits = list(self.root.glob(f"{derived_uid(TARGET, raise_id)}*.md"))
        assert len(hits) == 1
        return hits[0]

    def copy(self, raise_id: str = RID) -> tuple[dict[str, Any], str]:
        meta, body = parse_frontmatter(self.copy_path(raise_id).read_text(encoding="utf-8"))
        return dict(meta), body

    def edit(self, mutate: Any) -> None:
        """Edit the copy in the target and commit it, as a person would."""
        path = self.copy_path()
        meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
        meta, body = mutate(dict(meta), body)
        path.write_text(render_frontmatter(meta) + body, encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "edit"], check=True)

    def kinds(self) -> list[str]:
        return [r["kind"] for r in load_queue(self.store, TARGET) if r["disposition"] == "pending"]


class RetractEnv(Env):
    def retract(self, seq: int = 2, mid: int = 3, raise_id: str = RID, **over: Any) -> Outcome:
        return self.apply_retract(self.retract_msg(seq, mid, raise_id, **over))

    def retract_msg(self, seq: int = 2, mid: int = 3, raise_id: str = RID, **over: Any) -> dict:
        fields: dict[str, Any] = dict(
            record=KIND_RETRACT, raise_id=raise_id, seq=seq, message_id=_mid(mid),
            origin=ORIGIN, target=TARGET, proposer=PROPOSER, via="proposer",
            sent_at="2026-11-19T09:30:00Z", reason="withdrawn",
        )
        fields.update(over)
        return fields

    def apply_retract(self, record: object, location: str = "install_raw") -> Outcome:
        return rr.apply_retract(
            self.store, record, target_store_id=TARGET,
            mounts={TARGET: self.root}, asserter=COMPILER,
            store=self.store, location=location,
        )

    def gone(self, raise_id: str = RID) -> bool:
        return not list(self.root.glob(f"{derived_uid(TARGET, raise_id)}*.md"))

    def subjects(self) -> list[str]:
        return subprocess.run(
            ["git", "-C", str(self.root), "log", "--format=%s"],
            capture_output=True, text=True, check=True,
        ).stdout.splitlines()


@pytest.fixture
def env(tmp_path: Path) -> RetractEnv:
    e = RetractEnv(tmp_path)
    e.raise_and_accept()
    return e


@pytest.fixture
def waiting(tmp_path: Path) -> RetractEnv:
    e = RetractEnv(tmp_path)
    out = submit_raise(
        e.store, e.msg(), target_store_id=TARGET, mounts={TARGET: e.root}, asserter=COMPILER,
        store=e.store,
        location="install_raw",
    )
    assert out.status == "asked"
    return e


# AC1 -- the copy is found by the derived uid, nothing is scanned ------------


def test_ac1_copy_is_found_by_the_uid_derived_from_store_id_and_raise_id(
    env: RetractEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    real = rr._pages_at_uid

    def spy(root: Path, uid: str) -> list[Path]:
        asked.append(uid)
        return real(root, uid)

    monkeypatch.setattr(rr, "_pages_at_uid", spy)
    out = env.retract()
    assert out.status == rr.APPLIED and out.uid == derived_uid(TARGET, RID)
    assert asked == [derived_uid(TARGET, RID)]  # one lookup at the derived uid, no scan
    assert env.gone()


# AC2 -- the rows of the §7.2 table --------------------------------------------


def test_ac2_tombstone_is_followed_and_is_the_copy(env: RetractEnv) -> None:
    env.edit(lambda m, b: ({**m, "status": "folded", "folded_into": "the-other-page"}, b))
    out = env.retract()
    assert out.status == "asked", out
    [rec] = [r for r in load_queue(env.store, TARGET) if r["kind"] == rr.DECISION_KIND_RETRACT]
    assert rec["detail"]["reason"] == "folded"
    assert rec["detail"]["folded_into"] == "the-other-page"  # named, never touched
    assert not env.gone()


def test_ac2_nothing_at_the_uid_after_an_accepted_raise_is_recorded_and_stops(
    env: RetractEnv,
) -> None:
    env.copy_path().unlink()
    out = env.retract()
    assert out.status == rr.IGNORED and out.reason == "copy_removed"
    assert disposition_of(env.store, _mid(3)).reason == "copy_removed"  # type: ignore[union-attr]
    # An empty queue also has no pending kind, so this is the one outcome both old operands allowed.
    assert env.kinds() == []


def test_ac2_a_waiting_raise_is_withdrawn_and_both_messages_are_consumed(
    waiting: RetractEnv,
) -> None:
    assert waiting.kinds() == ["raise"]
    out = waiting.retract()
    assert out.status == rr.WITHDRAWN
    assert disposition_of(waiting.store, _mid(0)).reason == "withdrawn"  # type: ignore[union-attr]
    assert disposition_of(waiting.store, _mid(3)).reason == "withdrawn"  # type: ignore[union-attr]
    assert waiting.kinds() == []  # the raise's pending decision is settled
    assert [r["disposition"] for r in load_queue(waiting.store, TARGET)] == ["withdrawn"]
    assert is_rejected(waiting.store, RID)  # later messages for it are dropped
    assert waiting.gone()


def test_ac2_a_rejected_raise_is_recorded_and_stops(env: RetractEnv) -> None:
    _reject(env, RID2)
    out = env.retract(raise_id=RID2)
    assert out.status == rr.IGNORED and out.reason == "already_rejected"


def test_ac2_an_unknown_raise_is_recorded_and_stops(env: RetractEnv) -> None:
    out = env.retract(raise_id=RID2)
    assert out.status == rr.IGNORED and out.reason == "raise_unknown"
    assert not env.gone()  # the other raise's copy is untouched


def test_ac2_a_page_with_another_raise_id_is_never_touched_and_a_decision_is_raised(
    env: RetractEnv,
) -> None:
    path = env.copy_path()
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    block = dict(meta["raised_from"])
    block["raise_id"] = RID2
    meta["raised_from"] = block
    meta["sources"] = [f"raise:{RID2}"]
    path.write_text(render_frontmatter(meta) + body, encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    out = env.retract()
    assert out.status == "held" and out.reason == "uid_taken" and out.decision is not None
    assert path.read_text(encoding="utf-8") == before


def test_ac2_a_page_with_no_raised_from_is_never_touched(env: RetractEnv) -> None:
    path = env.copy_path()
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    del meta["raised_from"]
    path.write_text(render_frontmatter(meta) + body, encoding="utf-8")
    out = env.retract()
    assert out.status == "held" and out.reason == "uid_taken"
    assert path.exists()


# AC3 -- same location and same proposer, else a decision ----------------------


def test_ac3_a_different_proposer_is_a_decision_not_a_removal(env: RetractEnv) -> None:
    out = env.retract(proposer={"iss": PROPOSER["iss"], "sub": "9999"})
    assert out.status == "held" and out.reason == "sender_mismatch" and out.decision
    assert not env.gone()


def test_ac3_a_different_location_is_a_decision_not_a_removal(env: RetractEnv) -> None:
    out = env.apply_retract(env.retract_msg(), location="bench")
    assert out.status == "held" and out.reason == "sender_mismatch" and out.decision
    assert not env.gone()


def test_ac3_a_waiting_raise_is_not_withdrawn_by_another_proposer(waiting: RetractEnv) -> None:
    out = waiting.retract(proposer={"iss": PROPOSER["iss"], "sub": "9999"})
    assert out.status == "held" and out.reason == "sender_mismatch"
    assert waiting.kinds().count("raise") == 1  # still waiting


def test_ac3_same_location_and_proposer_is_applied_by_rule(env: RetractEnv) -> None:
    assert env.retract().status == rr.APPLIED


# AC4 -- an untouched copy is removed with the retirement mechanics ------------


def test_ac4_untouched_copy_is_removed_with_snapshot_then_removal_and_the_commit_line(
    env: RetractEnv,
) -> None:
    # An uncommitted change outside the projection: the snapshot commit keeps it.
    path = env.copy_path()
    text = path.read_text(encoding="utf-8").replace("---\n", "---\nupdated: 2026-11-19\n", 1)
    path.write_text(text, encoding="utf-8")
    out = env.retract(seq=2)
    assert out.status == rr.APPLIED and out.commit
    assert env.gone()
    subjects = env.subjects()
    assert subjects[0].startswith("chore(retire-pages): retire 1 page(s)")
    assert subjects[1].startswith("chore(retire-pages): provenance snapshot")  # snapshot first
    msg = subprocess.run(
        ["git", "-C", str(env.root), "log", "-1", "--format=%B", out.commit],
        capture_output=True, text=True, check=True,
    ).stdout
    assert f"\nAthenaeum-Raise: {RID} seq=2 retract\n" in "\n" + msg
    assert disposition_of(env.store, _mid(3)).disposition == "accepted"  # type: ignore[union-attr]
    assert not (env.root / "wiki").exists()  # a store root gets no index of its own


def test_ac4_pending_merges_naming_the_copy_are_withdrawn(env: RetractEnv) -> None:
    from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

    wiki = env.root / "wiki"
    wiki.mkdir()
    merges = wiki / "_pending_merges.md"
    write_pending_merge(
        merges,
            store=queue_store(merges), merge_target_name="Other", sources=[str(env.copy_path())],
        rationale="names the copy", draft_merged_body="merged", confidence=0.9,
    )
    subprocess.run(["git", "-C", str(env.root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(env.root), "commit", "-qm", "wiki"], check=True)
    assert env.retract().status == rr.APPLIED
    assert env.gone()
    assert parse_pending_merges(merges) == []
    assert (wiki / "_pending_merges_archive.md").is_file()


def test_ac4_a_failed_removal_records_nothing_so_it_is_retried(
    env: RetractEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Report:
        errors = ["boom"]
        committed = False

    monkeypatch.setattr(rr, "apply_retirement", lambda *a, **k: Report())
    with pytest.raises(RuntimeError):
        env.retract()
    assert disposition_of(env.store, _mid(3)) is None
    assert not env.gone()


# AC5 -- an edited copy asks; kept, the watch ends ------------------------------


def _edit_projected(env: RetractEnv) -> None:
    env.edit(lambda m, b: ({**m, "description": "Reworded here."}, b))


def test_ac5_a_kept_copy_records_later_messages_as_ended_and_ignores_them(
    env: RetractEnv,
) -> None:
    # Nothing in the package answers the decision (athenaeum#3952); a copy kept by an
    # earlier answer leaves its watch ended and a ``copy_kept`` row, which still stops
    # later messages.
    _edit_projected(env)
    env.edit(
        lambda m, b: ({**m, "raised_from": {**m["raised_from"], "watch": "ended"}}, b)
    )
    record_acceptance(
        env.store, disposition="held", reason="copy_kept", kind=KIND_RETRACT, raise_id=RID,
        message_id=_mid(2), seq=2, origin=ORIGIN, target=TARGET, proposer=PROPOSER,
        location="install_raw",
    )
    later = env.retract(seq=3, mid=4)
    assert later.status == rr.IGNORED and later.reason == "copy_ended"
    assert disposition_of(env.store, _mid(4)).reason == "copy_ended"  # type: ignore[union-attr]
    assert not env.gone()


def test_ac5_an_edited_copy_is_not_removed_and_a_decision_asks(env: RetractEnv) -> None:
    _edit_projected(env)
    out = env.retract()
    assert out.status == "asked" and out.decision
    assert not env.gone()
    assert env.kinds() == [rr.DECISION_KIND_RETRACT]
    assert "keep it as this store's own page" in out.decision["question"]


# athenaeum#3152 -- a retract is a removal path: an ``always`` rule protects the copy --


def _protect_copies(env: RetractEnv, rule_line: str = "| always | principle | policy | |") -> None:
    schema = env.kr / "wiki" / "_schema"
    schema.mkdir(parents=True, exist_ok=True)
    (schema / "types.md").write_text("| Type |\n|---|\n| principle |\n")
    (schema / "tags.md").write_text("| Tag |\n|---|\n| policy |\n")
    (schema / "relevance-policy.md").write_text(
        "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n" + rule_line + "\n"
    )


def test_retract_consults_the_shared_helper(
    env: RetractEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def fake(
        store: Any, candidates: list[Any], config: Any = None, *, knowledge_root: Any = None
    ) -> list[Any]:
        seen.append((store, [c.uid for c in candidates]))
        return []

    monkeypatch.setattr(rr, "find_policy_protected", fake)
    assert env.retract().status == rr.APPLIED
    assert seen == [(env.store, [derived_uid(TARGET, RID)])]


def test_retract_keeps_a_policy_protected_copy_and_asks(env: RetractEnv) -> None:
    _protect_copies(env)
    head = env.subjects()
    out = env.retract()
    assert out.status == "asked" and out.decision
    assert not env.gone()
    assert env.subjects() == head  # nothing removed, nothing committed
    assert env.kinds() == [rr.DECISION_KIND_RETRACT]
    assert out.decision["detail"]["reason"] == "protected"
    assert "protected by rule 1" in out.decision["question"]


def test_retract_without_a_policy_removes_as_before(env: RetractEnv) -> None:
    assert not (env.kr / "wiki" / "_schema" / "relevance-policy.md").exists()
    assert env.retract().status == rr.APPLIED and env.gone()


def test_retract_ignores_a_rule_that_does_not_match_the_copy(env: RetractEnv) -> None:
    _protect_copies(env, "| always | principle | other | |")
    (env.kr / "wiki" / "_schema" / "tags.md").write_text("| Tag |\n|---|\n| other |\n")
    assert env.retract().status == rr.APPLIED and env.gone()


# AC6 -- counter-example: a change outside the projection is still untouched ----


def test_ac6_a_change_outside_the_projection_leaves_the_copy_untouched_and_it_is_removed(
    env: RetractEnv,
) -> None:
    before = env.copy_path().read_text(encoding="utf-8")
    env.edit(lambda m, b: ({**m, "updated": "2026-11-19", "related": ["other"]}, b))
    assert env.copy_path().read_text(encoding="utf-8") != before  # whole page differs
    out = env.retract()
    assert out.status == rr.APPLIED
    assert env.gone()


# other behaviours ---------------------------------------------------------------


def test_redelivery_of_the_same_retract_is_a_duplicate(env: RetractEnv) -> None:
    env.retract()
    again = env.retract()
    assert again.status == "duplicate"


# the store raw-intake handler -----------------------------------------------------


@pytest.fixture
def registered() -> Any:
    saved = dict(sid.DEFAULT_REGISTRY._handlers)
    rr.register_retract_handler()
    rr.register_retract_handler()  # idempotent
    yield
    sid.DEFAULT_REGISTRY._handlers.clear()
    sid.DEFAULT_REGISTRY._handlers.update(saved)


def test_the_retract_handler_is_called_from_a_stores_raw_intake(
    tmp_path: Path, registered: Any
) -> None:
    kb = Kb(tmp_path)
    # raise through the same dispatcher, accept it, then a retract arrives
    kb.drop(TARGET, "a.jsonl", kb.batch(kb.env.msg()))
    first = kb.run()
    assert first.handled == 1
    [decision] = load_queue(kb.env.store, TARGET)
    _accept(kb.env.store, kb.env.root, kb.env.store, decision["id"])
    retract = {
        "record": "retract", "raise_id": RID, "seq": 2, "message_id": _mid(3),
        "origin": ORIGIN, "target": TARGET, "proposer": PROPOSER, "via": "proposer",
        "sent_at": "2026-11-19T09:30:00Z", "reason": "withdrawn",
    }
    kb.drop(TARGET, "b.jsonl", kb.batch(retract))
    report = kb.run()
    assert report.unhandled == 0 and report.handled == 1
    assert not list(kb.env.root.glob(f"{derived_uid(TARGET, RID)}*.md"))
    rows = list(sid._ledger_rows(kb.cache))
    assert rows[-1]["kind"] == "retract" and rows[-1]["outcome"] == "handled"
    assert sid.DEFAULT_REGISTRY.get(KIND_RAISE) is not None


def test_apply_retract_and_submit_raise_without_a_record_raise_type_error(
    env: RetractEnv,
) -> None:
    with pytest.raises(TypeError, match="record"):
        rr.apply_retract(env.store, target_store_id=TARGET,
            mounts={TARGET: env.root}, asserter=COMPILER,
        store=env.store,
                         location="install_raw")
    with pytest.raises(TypeError, match="record"):
        submit_raise(env.store, target_store_id=TARGET,
            mounts={TARGET: env.root}, asserter=COMPILER,
        store=env.store,
                     location="install_raw")


def test_apply_retract_and_submit_raise_without_a_queue_store_raise_type_error(
    env: RetractEnv,
) -> None:
    """athenaeum#3919 wave 2: the queue is a store's; there is no path to fall back to."""
    record = env.retract_msg()
    with pytest.raises(TypeError, match="queue_store"):
        rr.apply_retract(None, record, target_store_id=TARGET,
            mounts={TARGET: env.root}, asserter=COMPILER,
                         store=env.store, location="install_raw")
    with pytest.raises(TypeError, match="queue_store"):
        submit_raise(None, record, target_store_id=TARGET,
            mounts={TARGET: env.root}, asserter=COMPILER,
                     store=env.store, location="install_raw")


def test_a_retract_changes_only_the_target_of_two_mounted_stores(env: RetractEnv) -> None:
    other = env.kr / "other"
    shutil.copytree(env.root, other)

    def files(root: Path) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in root.glob("*.md")}

    before = files(other)
    assert before

    out = rr.apply_retract(
        env.store, env.retract_msg(), target_store_id=TARGET,
        mounts={"another-store": other, TARGET: env.root}, asserter=COMPILER,
        store=env.store, location="install_raw",
    )

    assert env.gone(), out
    assert files(other) == before


def test_a_raise_reads_only_the_target_of_two_mounted_stores(env: RetractEnv) -> None:
    fresh = "rs_" + "z" * 20
    other = env.kr / "other"
    other.mkdir()
    taken = other / f"{derived_uid(TARGET, fresh)}-elsewhere.md"
    taken.write_text("---\nuid: x\n---\n", encoding="utf-8")

    out = submit_raise(
        env.store, env.msg(raise_id=fresh, message_id=_mid(7)), target_store_id=TARGET,
        mounts={"another-store": other, TARGET: env.root}, asserter=COMPILER,
        store=env.store, location="install_raw",
    )

    assert out.status == "asked", out
