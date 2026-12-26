# SPDX-License-Identifier: Apache-2.0
"""The sync, push and receipts writers run under an open store (athenaeum#3864).

Each test drives a real entry point (the librarian's pull and push, the store intake
phase, the nightly anchor, the ``receipts`` CLI) and asserts that none of the group's
writes took the unbound branch of ``DirView._access``, and that the write happened.
People and organisations are invented.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import librarian, storage
from athenaeum.cli import main
from athenaeum.store_decisions import load_queue, resolve_mounts
from athenaeum.sync_integrate import (
    answer_held_decision,
    integrate_remote,
)
from tests import test_receipt_anchoring as anchoring
from tests import test_receipt_sealers as sealers
from tests.fixtures.two_clone_harness import make_two_clone_harness
from tests.store_support import run_roots
from tests.test_raise_acceptance import (
    TARGET,
    _git_identity,  # noqa: F401 - autouse fixture
)
from tests.test_store_intake_dispatch import Kb
from tests.test_sync_filing_checks import (
    ACME,
    JORDAN,
    ME,
    PRIYA,
    STORE,
    contact,
    declaration_text,
    kr_store,
    page,
)
from tests.test_sync_held_decision import Env as HeldEnv
from tests.unbound_writes import record_unbound_writes

SYNC_MODULES = ("store_decisions.py", "sync_integrate.py")
RECEIPT_MODULES = ("transcript_receipts.py", "witness_anchor.py")


def _config(surface_root: Path) -> dict[str, Any]:
    return {
        "owner": {"asserter": ME},
        "storage": {
            "adapters": {"pages": {"backing_store": "markdown", "surface_root": str(surface_root)}}
        },
    }


# -- the librarian's pull and push --------------------------------------------------


def test_the_push_files_its_filing_check_decision_under_an_open_store(tmp_path: Path) -> None:
    (tmp_path / "h").mkdir()
    seed = {"jordan.md": JORDAN, "priya.md": PRIYA, "_store/access.yaml": declaration_text()}
    hh = make_two_clone_harness(tmp_path / "h", seed=seed)
    kr = kr_store(tmp_path / "kr")
    cfg = _config(hh.second.root)
    hh.first.commit("acme.md", ACME)
    assert hh.first.push().ok
    hh.second.commit(
        "jordan.md",
        page("person-jordan-reyes", "Jordan Reyes", sections=contact("Email: pr@example.org")),
    )
    state = librarian.SurfaceSyncState()
    with record_unbound_writes() as writes:
        librarian._maybe_pull_before_run(
            kr, config=cfg, pull_before_run=True, dry_run=False, surface_sync=state
        )
        librarian._maybe_push_after_run(
            kr,
            config=cfg,
            push_after_run=True,
            dry_run=False,
            head_at_start=None,
            surface_sync=state,
        )
    (item,) = load_queue(kr, STORE)  # the write happened
    assert item["kind"] == "filing-check"
    assert not writes.from_modules(*SYNC_MODULES), writes.describe()


def test_the_pull_files_a_held_page_decision_under_an_open_store(tmp_path: Path) -> None:
    env = HeldEnv(tmp_path)
    env.contested()
    state = librarian.SurfaceSyncState()
    with record_unbound_writes() as writes:
        librarian._maybe_pull_before_run(
            env.store, config=env.config, pull_before_run=True, dry_run=False, surface_sync=state
        )
    (rec,) = env.queue()  # the write happened
    assert rec["kind"] == "held-page"
    assert not writes.from_modules(*SYNC_MODULES), writes.describe()


# -- the store intake phase ---------------------------------------------------------


def _intake_ctx(kb: Kb) -> librarian.RunContext:
    ctx = librarian.RunContext.__new__(librarian.RunContext)
    ctx.knowledge_root = kb.kr
    ctx.config = kb.config
    ctx.dry_run = False
    return run_roots(ctx)


def test_the_store_intake_phase_files_a_decision_under_an_open_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb = Kb(tmp_path)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(kb.cache))
    kb.drop(TARGET, "junk.jsonl", "this is not a batch\n")
    with record_unbound_writes() as writes:
        librarian._run_store_intake_phase(_intake_ctx(kb))
    assert [d["kind"] for d in load_queue(kb.store, TARGET)] == ["intake_nonconforming"]
    assert not writes.from_modules(*SYNC_MODULES, "decay_sweep.py"), writes.describe()


def test_the_store_intake_phase_resolves_a_decision_under_an_open_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb = Kb(tmp_path)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(kb.cache))
    raised = kb.env.msg()
    retract = {
        "record": "retract",
        "raise_id": raised["raise_id"],
        "seq": 2,
        "message_id": "rm_7d2c5w4kq4t3h6vx5pnc",
        "origin": raised["origin"],
        "target": TARGET,
        "proposer": raised["proposer"],
        "via": "proposer",
        "sent_at": "2026-11-19T09:30:00Z",
        "reason": "withdrawn",
    }
    kb.drop(TARGET, "a.jsonl", kb.batch(raised))
    kb.drop(TARGET, "r.jsonl", kb.batch(retract))
    with record_unbound_writes() as writes:
        librarian._run_store_intake_phase(_intake_ctx(kb))
    assert [d["disposition"] for d in load_queue(kb.store, TARGET)] == ["withdrawn"]
    assert not writes.from_modules(*SYNC_MODULES), writes.describe()


# -- the nightly anchor and the receipts CLI ----------------------------------------


def test_the_nightly_anchor_writes_its_records_under_an_open_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    knowledge_root, _wiki, ledger = anchoring._ledger_with_receipts(tmp_path)
    monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(ledger))
    monkeypatch.setattr(librarian.FilesystemStore, "snapshot", lambda self, label: None)
    ctx = librarian.RunContext.__new__(librarian.RunContext)
    ctx.knowledge_root = knowledge_root
    ctx.wiki_root = knowledge_root / "wiki"
    ctx.config = {"librarian": {"witness_ledger_enabled": True}}
    ctx.dry_run = False
    ctx.lock = anchoring._HeldLock()
    run_roots(ctx)
    anchoring._append_witness_turn(ledger, prompt_digest="sha256:" + "a" * 64)
    with record_unbound_writes() as writes:
        librarian._maybe_run_nightly_anchor(ctx)
    store = anchoring._store_of(knowledge_root / "wiki")
    assert anchoring.iter_stored_anchors(store, anchoring.MONTH)
    assert anchoring._mirror_records(knowledge_root / "wiki")  # the mirror appended
    assert not writes.from_modules(*RECEIPT_MODULES), writes.describe()


def test_receipts_anchor_writes_its_records_under_an_open_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    knowledge_root, _wiki, ledger = anchoring._ledger_with_receipts(tmp_path)
    monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(ledger))
    anchoring._append_witness_turn(ledger, prompt_digest="sha256:" + "a" * 64)
    # An attestation that carries a proof file: the mirror copies it too.
    (ledger / "anchors").mkdir(parents=True, exist_ok=True)
    (ledger / "anchors" / "stamp.ots").write_bytes(b"proof-bytes")
    anchoring.witness_helpers.append_line(
        ledger,
        kind="anchor",
        hook_version="athenaeum-witness test",
        extra={
            "subject": "session-end",
            "digest": "sha256:" + "b" * 64,
            "op": "anchor",
            "attestation": {
                "source": "opentimestamps",
                "status": "pending",
                "claimed_time": "2026-10-28T00:00:00.000Z",
                "proof_path": "anchors/stamp.ots",
                "detail": {},
            },
        },
    )
    with record_unbound_writes() as writes:
        rc = main(["receipts", "anchor", "--path", str(knowledge_root), "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["mirrored"] >= 1
    copied = list((knowledge_root / "wiki" / "_witness_anchors" / "proofs").glob("*.ots"))
    assert [c.read_bytes() for c in copied] == [b"proof-bytes"]  # _copy_proof wrote it
    assert not writes.from_modules(*RECEIPT_MODULES), writes.describe()


def test_receipts_seal_appends_its_seals_under_an_open_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = sealers.Ed25519PrivateKey.generate()
    bin_dir = tmp_path / "fixture-bin"
    sealers._fake_op(
        bin_dir, private=sealers._openssh_private(key), public=sealers._openssh_public(key)
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv(sealers.OP_SERVICE_ACCOUNT_TOKEN_ENV, "svc-token")
    knowledge_root = tmp_path / "knowledge"
    wiki = knowledge_root / "wiki"
    for n in range(3):
        sealers._ledger_line(anchoring._store_of(wiki), knowledge_root, f"digest{n}")
    (knowledge_root / "athenaeum.yaml").write_text(
        "librarian:\n"
        "  receipt_sealer: signing\n"
        "  receipt_signing:\n"
        "    key_provider: onepassword\n"
        f"    op_reference: {sealers.PRIVATE_REF}\n"
        f"    public_key_ref: {sealers.PUBLIC_REF}\n",
        encoding="utf-8",
    )
    with record_unbound_writes() as writes:
        assert main(["receipts", "seal", "--path", str(knowledge_root)]) == 0
    seals = sealers.iter_stored_seals(anchoring._store_of(wiki), sealers.MONTH)
    assert len(seals) == 1  # the seal was appended
    assert not writes.from_modules(*RECEIPT_MODULES), writes.describe()


def test_a_held_page_answer_writes_under_an_open_store(tmp_path: Path) -> None:
    env = HeldEnv(tmp_path)
    env.contested()
    integrate_remote(env.h.second.root, "main", env.settings())
    (rec,) = env.queue()
    with record_unbound_writes() as writes:
        answer_held_decision(
            storage.dir_view(env.h.second.root),
            env.store,
            store_id=STORE,
            decision_id=rec["id"],
            answer="take-local",
            mounts=resolve_mounts(env.store, env.config),
            asserter=ME,
        )
    assert env.queue()[0]["disposition"] == "answered-take-local"  # both writes happened
    assert "Initech" in env.pages_text()
    assert not writes.from_modules(*SYNC_MODULES), writes.describe()


def test_a_recorded_review_run_is_appended_under_an_open_store(tmp_path: Path) -> None:
    # record_review_run has no in-tree caller: it is driven directly, as a library call.
    from athenaeum.store_access import Review
    from athenaeum.store_reviews import RUNNABLE, ReviewStatus, load_review_runs, record_review_run

    store = kr_store(tmp_path)
    review = Review(name="weekly", source=STORE, every="7d", criteria="invented")
    status = ReviewStatus(review=review, state=RUNNABLE, due=True, last_run=None)
    with record_unbound_writes() as writes:
        record_review_run(store, STORE, status, "rev-1", {"checked": 3})
    assert [r.revision for r in load_review_runs(store, STORE)] == ["rev-1"]
    assert not writes.from_modules("store_reviews.py"), writes.describe()
