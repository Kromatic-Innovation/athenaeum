# SPDX-License-Identifier: Apache-2.0
"""The cross-store question queue (athenaeum#3302, access epic athenaeum#3282)."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum import storage
from athenaeum.access import xqueue
from athenaeum.access.decision import AccessContext
from athenaeum.access.policy import Policy, compile_policy
from athenaeum.access.vocab import Channel, IdentityProof, PrincipalKind, Reason
from athenaeum.decisions import list_pending_decisions
from athenaeum.storage import local

SECRET = "the-confidential-diagnosis-text"


def _block(**over: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "version": 2,
        "operator": "person:ada",
        "hosts": {
            "desk": {"client": "desk-app", "type": "confidential"},
            "web": {"client": "web-widget", "type": "public"},
        },
        "stores": {
            "company": {"location": "company", "hosts": ["desk"], "audit_reads": False},
            "people": {
                "location": "people",
                "per_principal": True,
                "hosts": ["desk", "web"],
                "identity": {"min": "local-account"},
                "audit_reads": False,
            },
            "notes": {"location": "notes"},
        },
        "roles": {"reader": ["read"], "steward": ["read", "manage-policy"]},
        "grants": [
            {"to": "person:ada", "role": "steward", "on": ["company", "people"]},
            {"to": "person:bram", "role": "reader", "on": "company"},
            {"to": "person:cleo", "role": "reader", "on": "people"},
            {"to": "person:dana", "role": "reader", "on": "notes"},
        ],
        "detector": {"read": True},
    }
    block.update(over)
    return block


@pytest.fixture
def policy() -> Policy:
    return compile_policy(_block())


@pytest.fixture
def cache(tmp_path: Path) -> Path:
    return tmp_path / "cache"


def _ctx(policy: Policy, who: str, **over: Any) -> AccessContext:
    fields: dict[str, Any] = dict(
        policy=policy,
        principal_id=f"person:{who}",
        kind=PrincipalKind.PERSON,
        known=True,
        active=True,
        channel=Channel.CLI,
        proof=IdentityProof.LOCAL_ACCOUNT,
    )
    fields.update(over)
    return AccessContext(**fields)


COMPANY = ("company", "pages/acme.md")
PEOPLE = ("people", "pages/acme-contact.md")


def _queue(policy: Policy, cache: Path) -> str:
    pair = xqueue.enqueue(policy, COMPANY, PEOPLE, cache_dir=cache)
    assert pair is not None
    return pair


def test_pair_id_is_stable_symmetric_and_opaque() -> None:
    a = xqueue.pair_id(COMPANY, PEOPLE)
    assert a == xqueue.pair_id(PEOPLE, COMPANY) == xqueue.pair_id(COMPANY, PEOPLE)
    assert a.startswith("x-") and "company" not in a and "acme" not in a
    assert a != xqueue.pair_id(COMPANY, ("people", "pages/other.md"))


def test_derived_readers_are_the_intersection(policy: Policy) -> None:
    assert xqueue.derived_readers(policy, "company", "people") == ("person:ada",)
    assert xqueue.derived_readers(policy, "company", "notes") == ()


def test_anyone_and_everyone_cover_a_named_reader() -> None:
    block = _block(
        grants=[
            {"to": "anyone", "rights": ["read"], "on": "company"},
            {"to": "everyone", "rights": ["read"], "on": "notes"},
            {"to": "person:cleo", "rights": ["read"], "on": ["people", "notes"]},
        ]
    )
    pol = compile_policy(block)
    assert xqueue.derived_readers(pol, "company", "people") == ("person:cleo",)
    assert xqueue.derived_readers(pol, "company", "notes") == ("everyone", "person:cleo")


def test_only_readers_of_both_see_the_question(policy: Policy, cache: Path) -> None:
    pair = _queue(policy, cache)
    assert [i["pair"] for i in xqueue.list_items(_ctx(policy, "ada"), cache_dir=cache)] == [pair]
    for one_side in ("bram", "cleo", "dana"):
        assert xqueue.list_items(_ctx(policy, one_side), cache_dir=cache) == []
        with pytest.raises(xqueue.XQueueRefused, match="not-permitted"):
            xqueue.mark_handled(_ctx(policy, one_side), pair, cache_dir=cache)
        with pytest.raises(xqueue.XQueueRefused, match="not-permitted"):
            xqueue.read_pair_log(_ctx(policy, one_side), pair, cache_dir=cache)


def test_unknown_pair_and_denied_pair_answer_alike(policy: Policy, cache: Path) -> None:
    pair = _queue(policy, cache)
    bram = _ctx(policy, "bram")
    with pytest.raises(xqueue.XQueueRefused) as denied:
        xqueue.mark_handled(bram, pair, cache_dir=cache)
    with pytest.raises(xqueue.XQueueRefused) as unknown:
        xqueue.mark_handled(bram, "x-" + "0" * 32, cache_dir=cache)
    assert str(denied.value) == str(unknown.value) == "not-permitted"


def test_inherited_conditions_are_the_stricter_of_both(policy: Policy) -> None:
    cond = xqueue.inherited_conditions(policy, "company", "people")
    assert cond.hosts == ("desk",)
    assert cond.identity_min == "local-account"
    assert cond.audit_reads is True
    only_web = xqueue.inherited_conditions(
        compile_policy(
            _block(
                stores={
                    "company": {"hosts": ["desk"]},
                    "people": {"hosts": ["web"], "client_type": ["public"]},
                },
                grants=[],
            )
        ),
        "company",
        "people",
    )
    assert only_web.hosts == () and only_web.client_types == ("public",)


def test_a_host_allowed_by_only_one_store_is_refused(policy: Policy, cache: Path) -> None:
    pair = _queue(policy, cache)
    http = dict(
        channel=Channel.HTTP,
        proof=IdentityProof.TOKEN_VERIFIED,
        client_type="public",
    )
    on_web = _ctx(policy, "ada", host="web", **http)  # people lists web, company does not
    assert xqueue.list_items(on_web, cache_dir=cache) == []
    with pytest.raises(xqueue.XQueueRefused, match="host-not-allowed"):
        xqueue.mark_handled(on_web, pair, cache_dir=cache)
    on_desk = _ctx(
        policy,
        "ada",
        host="desk",
        client_type="confidential",
        **{k: v for k, v in http.items() if k != "client_type"},
    )
    assert len(xqueue.list_items(on_desk, cache_dir=cache)) == 1


def test_the_stricter_identity_proof_applies(policy: Policy, cache: Path) -> None:
    _queue(policy, cache)
    weak = _ctx(policy, "ada", proof=IdentityProof.DECLARED)
    assert xqueue.list_items(weak, cache_dir=cache) == []


def test_reads_are_always_audited_despite_audit_reads_false(policy: Policy, cache: Path) -> None:
    pair = _queue(policy, cache)
    xqueue.list_items(_ctx(policy, "ada"), cache_dir=cache)
    rows = xqueue.read_pair_log(_ctx(policy, "ada"), pair, cache_dir=cache)
    assert [(r["right"], r["reason_ref"]) for r in rows] == [
        ("write", "enqueued"),
        ("read", "listed"),
        ("read", "log"),  # reading the log is itself logged first
    ]
    assert rows[0]["principal"] == xqueue.DETECTOR_PRINCIPAL and rows[0]["kind"] == "detector"


def test_the_pair_log_is_its_own_chain_and_refusals_stay_off_it(
    policy: Policy, cache: Path
) -> None:
    pair = _queue(policy, cache)
    with pytest.raises(xqueue.XQueueRefused):
        xqueue.mark_handled(_ctx(policy, "bram"), pair, cache_dir=cache)
    pair_rows = local.ledger("access_decision_log", cache_dir=cache, key=pair).read()
    assert [r["reason_ref"] for r in pair_rows] == ["enqueued"]
    (main,) = local.ledger("access_decision_log", cache_dir=cache, key="main").read()
    assert main["outcome"] == "denied" and main["resource"] == f"xqueue:{pair}"


def test_mark_handled_by_a_reader_and_not_asked_again(policy: Policy, cache: Path) -> None:
    pair = _queue(policy, cache)
    done = xqueue.mark_handled(_ctx(policy, "ada"), pair, cache_dir=cache)
    assert done["status"] == "handled" and done["handled_by"] == "person:ada"
    assert xqueue.list_items(_ctx(policy, "ada"), cache_dir=cache) == []
    assert len(xqueue.list_items(_ctx(policy, "ada"), cache_dir=cache, include_handled=True)) == 1
    assert xqueue.enqueue(policy, PEOPLE, COMPANY, cache_dir=cache) is None


def test_enqueue_is_idempotent(policy: Policy, cache: Path) -> None:
    first = _queue(policy, cache)
    assert xqueue.enqueue(policy, PEOPLE, COMPANY, cache_dir=cache) is None
    assert len(local.area("access_xqueue", cache_dir=cache).list()) == 1
    assert first == xqueue.pair_id(COMPANY, PEOPLE)


def test_detector_scope(policy: Policy) -> None:
    assert xqueue.detector_can_compare(policy, "company", "people")
    no_read = compile_policy(_block(detector={"read": False}))
    assert not xqueue.detector_can_compare(no_read, "company", "people")
    assert not xqueue.detector_can_compare(
        compile_policy({k: v for k, v in _block().items() if k != "detector"}), "company", "notes"
    )
    assert not xqueue.detector_can_compare(Policy.single_owner(), "a", "b")
    assert not xqueue.detector_can_compare(policy, "company", "missing")
    # a per-principal store nobody holds standing read on is not compared
    nobody = compile_policy(
        _block(grants=[{"to": "person:bram", "rights": ["read"], "on": "company"}])
    )
    assert not xqueue.detector_can_compare(nobody, "company", "people")


def test_single_owner_and_missing_detector_queue_nothing(cache: Path, policy: Policy) -> None:
    assert xqueue.enqueue(Policy.single_owner(), COMPANY, PEOPLE, cache_dir=cache) is None
    off = compile_policy(_block(detector={"read": False}))
    assert xqueue.enqueue(off, COMPANY, PEOPLE, cache_dir=cache) is None
    assert xqueue.enqueue(policy, COMPANY, ("people", "  "), cache_dir=cache) is None
    assert not (cache / "access-xqueue").exists()


def test_unanswerable_pairs_are_listed_for_manage_policy_only(policy: Policy) -> None:
    assert xqueue.unanswerable_pairs(_ctx(policy, "ada"), policy) == [
        ("company", "notes"),
        ("notes", "people"),
    ]
    for other in ("bram", "dana"):
        with pytest.raises(xqueue.XQueueRefused, match="not-permitted"):
            xqueue.unanswerable_pairs(_ctx(policy, other), policy)
    # acts need a local channel
    http = _ctx(policy, "ada", channel=Channel.HTTP, host="desk", client_type="confidential")
    with pytest.raises(xqueue.XQueueRefused):
        xqueue.unanswerable_pairs(http, policy)


def test_the_count_is_off_by_default_and_on_by_request(cache: Path) -> None:
    off = compile_policy(_block())
    xqueue.enqueue(off, ("company", "a.md"), ("notes", "b.md"), cache_dir=cache)
    assert xqueue.unanswerable_count(off, cache_dir=cache) is None
    on = compile_policy(_block(cross_queues={"report_unanswerable": True}))
    assert xqueue.unanswerable_count(on, cache_dir=cache) == 1
    xqueue.enqueue(on, COMPANY, PEOPLE, cache_dir=cache)  # answerable: not counted
    assert xqueue.unanswerable_count(on, cache_dir=cache) == 1


def test_store_for_surface(policy: Policy) -> None:
    assert xqueue.store_for_surface(policy, "company") == "company"
    renamed = compile_policy(_block(stores={"c": {"location": "recipes"}}, grants=[]))
    assert xqueue.store_for_surface(renamed, "recipes") == "c"
    assert xqueue.store_for_surface(policy, "nope") is None
    assert xqueue.store_for_surface(None, "company") is None


# ---------------------------------------------------------------------------
# no value copied; one-side readers see no difference
# ---------------------------------------------------------------------------


def _snapshot(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name != ".athenaeum.lock" and "journal" not in p.parts
    }


def _surface_config(access_block: dict[str, Any] | None) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "storage": {
            "adapters": {
                "recipes": {
                    "backing_store": "markdown",
                    "surface_root": "recipes",
                    "corpus_policy": {"embedded": True},
                }
            }
        },
        "librarian": {"heartbeat_interval": 0},
    }
    if access_block is not None:
        cfg["access"] = access_block
    return cfg


_BODY_A = f"The patient record says {SECRET} and the venture focus is Kromatic."
_BODY_B = f"Tristan's primary venture is Kromatic, and {SECRET} is not mentioned."
_VECS = {_BODY_A: [1.0, 0.0], _BODY_B: [0.98, 0.2]}


def _embed(texts: list[str]) -> list[list[float]] | None:
    return [_VECS.get(t.strip(), [0.0, 0.0]) for t in texts]


def _comparator() -> MagicMock:
    client = MagicMock()
    response = MagicMock()
    response.content = [
        MagicMock(
            text=json.dumps(
                {
                    "content_relation": "equivalent",
                    "conflicting_passages": [],
                    "predicate_a": "p",
                    "predicate_b": "q",
                    "rationale": "r",
                }
            )
        )
    ]
    client.messages.create.return_value = response
    return client


def _run_dedupe(kroot: Path, cfg: dict[str, Any], cache: Path, **kw: Any) -> list[dict[str, Any]]:
    from athenaeum import wiki_dedupe
    from athenaeum.wiki_dedupe import propose_wiki_page_merges

    with pytest.MonkeyPatch.context() as mp:
        # Discovery lists top-level ``wiki/`` pages only, so a pair on two surfaces does not
        # arise there today. Make the pass see venture-b as a page of the recipes store.
        mp.setattr("athenaeum.wiki_dedupe.same_surface", lambda locator, *paths: False)
        real = wiki_dedupe._surface_ref
        mp.setattr(
            "athenaeum.wiki_dedupe._surface_ref",
            lambda loc, path: (
                ("recipes", "venture.md") if path.name == "venture-b.md" else real(loc, path)
            ),
        )
        from athenaeum.storage.runlock import RunLock

        lock = RunLock(kroot)
        with lock:
            return propose_wiki_page_merges(
                storage.facade_for(kroot, {"storage": {"history": "none"}}),
                list_pending=list_pending_decisions,
                config=cfg,
                threshold=0.8,
                embedding_provider=_embed,
                client=_comparator(),
                cache_dir=cache,
                lock=lock,
                **kw,
            )


def _seed(kroot: Path) -> None:
    (kroot / "wiki").mkdir(parents=True)
    (kroot / "recipes").mkdir()
    (kroot / "wiki" / "venture-a.md").write_text(
        f"---\nname: venture\ntype: concept\n---\n{_BODY_A}\n", encoding="utf-8"
    )
    (kroot / "wiki" / "venture-b.md").write_text(
        f"---\nname: venture\ntype: concept\n---\n{_BODY_B}\n", encoding="utf-8"
    )


def _policy_block() -> dict[str, Any]:
    return {
        "version": 2,
        "operator": "person:ada",
        "stores": {"wiki": {"location": "wiki"}, "recipes": {"location": "recipes"}},
        "roles": {"reader": ["read"]},
        "grants": [
            {"to": "person:ada", "role": "reader", "on": ["wiki", "recipes"]},
            {"to": "person:bram", "role": "reader", "on": "wiki"},
        ],
        "detector": {"read": True},
    }


def test_detection_queues_references_and_changes_nothing_else(tmp_path: Path) -> None:
    kroot, cache = tmp_path / "kb", tmp_path / "cache"
    _seed(kroot)
    cfg = _surface_config(_policy_block())
    pol = compile_policy(cfg["access"])
    bram = _ctx(pol, "bram")
    bram_view = xqueue.list_items(bram, cache_dir=cache)
    # The same corpus, run without an access block: the one-side reader's baseline.
    plain_root = tmp_path / "plain"
    _seed(plain_root)
    _run_dedupe(plain_root, _surface_config(None), tmp_path / "plain-cache")
    assert not (tmp_path / "plain-cache" / "access-xqueue").exists()

    written: list[bytes] = []
    real_put = local.Area.put

    def spy(self: Any, name: str, data: bytes, **kw: Any) -> None:
        written.append(data)
        real_put(self, name, data, **kw)

    mp = pytest.MonkeyPatch()
    mp.setattr(local.Area, "put", spy)
    try:
        results = _run_dedupe(kroot, cfg, cache)
    finally:
        mp.undo()

    assert results == []  # the cross-store pair is still not proposed as a merge
    # one-side reader: stores, queue view and log view are exactly as before
    assert _snapshot(kroot) == _snapshot(plain_root)
    assert xqueue.list_items(bram, cache_dir=cache) == bram_view == []
    # the question exists for a reader of both
    (item,) = xqueue.list_items(_ctx(pol, "ada"), cache_dir=cache)
    assert item["stores"] == ["recipes", "wiki"] and item["refs"] == ["venture.md", "venture-a.md"]
    # no value copied: nothing written to the queue, and nothing under the cache, holds a value
    assert len(written) == 1 and SECRET.encode() not in written[0]
    for path in cache.rglob("*"):
        if path.is_file():
            assert SECRET.encode() not in path.read_bytes()
    assert set(item) == {"version", "pair", "stores", "refs", "kind", "status", "created"}


def test_no_access_block_keeps_todays_skip(tmp_path: Path) -> None:
    kroot, cache = tmp_path / "kb", tmp_path / "cache"
    _seed(kroot)
    assert _run_dedupe(kroot, _surface_config(None), cache) == []
    assert not cache.exists() or not any(cache.rglob("*xqueue*"))


def test_detector_off_keeps_todays_skip(tmp_path: Path) -> None:
    kroot, cache = tmp_path / "kb", tmp_path / "cache"
    _seed(kroot)
    block = copy.deepcopy(_policy_block())
    block["detector"] = {"read": False}
    _run_dedupe(kroot, _surface_config(block), cache)
    assert not (cache / "access-xqueue").exists()


def test_dry_run_queues_nothing(tmp_path: Path) -> None:
    kroot, cache = tmp_path / "kb", tmp_path / "cache"
    _seed(kroot)
    _run_dedupe(kroot, _surface_config(_policy_block()), cache, dry_run=True)
    assert not (cache / "access-xqueue").exists()


def test_decision_reasons_use_the_closed_vocabulary(policy: Policy, cache: Path) -> None:
    pair = _queue(policy, cache)
    ctx = replace(_ctx(policy, "ada"), known=False)
    with pytest.raises(xqueue.XQueueRefused):
        xqueue.mark_handled(ctx, pair, cache_dir=cache)
    (row,) = local.ledger("access_decision_log", cache_dir=cache, key="main").read()
    assert row["reason"] == Reason.UNKNOWN_PRINCIPAL.value


def test_surface_ref_is_relative_to_the_pages_own_surface(tmp_path: Path) -> None:
    from athenaeum.store_boundary import locator_for
    from athenaeum.wiki_dedupe import _surface_ref

    kroot = tmp_path / "kb"
    _seed(kroot)
    (kroot / "recipes").mkdir(exist_ok=True)
    page = kroot / "recipes" / "soup.md"
    page.write_text("---\nname: soup\ntype: concept\n---\nbody\n", encoding="utf-8")
    locator = locator_for(
        storage.facade_for(kroot, {"storage": {"history": "none"}}), _surface_config(None)
    )
    assert _surface_ref(locator, page) == ("recipes", "soup.md")
    assert _surface_ref(locator, kroot / "wiki" / "venture-a.md") == ("wiki", "venture-a.md")
