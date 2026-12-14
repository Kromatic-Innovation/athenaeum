# SPDX-License-Identifier: Apache-2.0
"""First-seen writers, deliberate acceptance and clone detection (athenaeum#3301).

One obviously named test per acceptance criterion, then the edges: tampered records,
quorum, removal, links, the CLI and the status notice. Two cache directories stand for two
installations; one directory stands for the shared store they both write to.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access, cli
from athenaeum.access import install_key, writers
from athenaeum.access.vocab import Channel
from athenaeum.status import format_status, status
from athenaeum.storage import DEFAULT_ADAPTER_NAME, local

STORE = DEFAULT_ADAPTER_NAME


@pytest.fixture(autouse=True)
def _fresh_locations() -> Any:
    local._reset_store_locations()
    yield
    local._reset_store_locations()


@pytest.fixture
def install(tmp_path: Path) -> Any:
    """``install("a")`` -> (cache dir, full fingerprint) of a distinct installation."""

    def make(name: str) -> tuple[Path, str]:
        cache = tmp_path / name
        return cache, install_key.installation_id(cache)[1]

    return make


@pytest.fixture
def shared(tmp_path: Path) -> Path:
    root = tmp_path / "shared-store"
    root.mkdir()
    return root


def _accept(
    cache: Path, shared: Path, fingerprint: str, person: str = "carol", **kw: Any
) -> writers.Introduction:
    return writers.accept(
        fingerprint,
        person,
        store_id=STORE,
        store_root=shared,
        context=access.context.cli(),
        config={},
        cache_dir=cache,
        **kw,
    )


def _members(
    shared: Path, own: str, acceptance: Any = "any-member", seed: dict[str, str] | None = None
) -> dict[str, str]:
    return writers.accepted_writers(
        shared,
        store_id=STORE,
        own_fingerprint=own,
        acceptance=acceptance,
        local_members=seed,
    )


# -- AC1: acceptance requires the full fingerprint -------------------------------------


def test_acceptance_requires_the_full_fingerprint(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    _, fp_c = install("c")
    body = fp_c.removeprefix("SHA256:")
    for bad in (
        fp_c[:20],  # a prefix
        fp_c[:-1],  # truncated by one character
        "sha256:" + body,  # the prefix mangled to lowercase
        body,  # missing "SHA256:"
        fp_c + "A",  # too long
        "",
    ):
        with pytest.raises(writers.WritersError, match="FULL fingerprint"):
            _accept(cache_a, shared, bad)
    assert not list(shared.rglob("*.json")), "a refused acceptance writes nothing"
    intro = _accept(cache_a, shared, fp_c, "carol")
    assert intro.fingerprint == fp_c and intro.introducer == fp_a and intro.person == "carol"
    assert list((shared / "_store" / "introductions").glob("*.json"))


def test_acceptance_from_a_non_local_channel_is_refused_even_with_the_right(
    install: Any, shared: Path
) -> None:
    cache_a, _ = install("a")
    _, fp_c = install("c")
    over_http = access.context.http(("person", "ada"), "client")
    with pytest.raises(writers.WritersRefused):
        writers.accept(
            fp_c,
            "carol",
            store_id=STORE,
            store_root=shared,
            context=over_http,
            config={},
            cache_dir=cache_a,
        )
    assert over_http.channel == Channel.HTTP.value
    assert not list(shared.rglob("*.json"))


def test_the_acts_need_manage_identities_and_a_grant_when_there_is_a_policy(
    install: Any, shared: Path, tmp_path: Path
) -> None:
    cache_a, _ = install("a")
    _, fp_c = install("c")
    config = {
        "access": {
            "version": 2,
            "operator": "person:ada",
            "stores": {STORE: {"location": STORE}},
            "grants": [{"to": "anyone", "rights": ["read"], "on": STORE}],
        }
    }
    with pytest.raises(writers.WritersRefused):
        writers.accept(
            fp_c,
            "carol",
            store_id=STORE,
            store_root=shared,
            context=access.context.cli(),
            config=config,
            knowledge_root=tmp_path,
            cache_dir=cache_a,
        )
    config["access"]["grants"].append(
        {"to": "owner", "rights": ["read", "manage-identities"], "on": STORE}
    )
    writers.accept(
        fp_c,
        "carol",
        store_id=STORE,
        store_root=shared,
        context=access.context.cli(),
        config=config,
        knowledge_root=tmp_path,
        cache_dir=cache_a,
    )


# -- AC2: an introduction is honoured by peers -----------------------------------------


def test_an_introduction_is_honoured_by_peers_under_any_member(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    _, fp_b = install("b")
    _, fp_c = install("c")
    _accept(cache_a, shared, fp_c, "carol")
    # Install B knows A as a member (its own set); it never accepted C itself.
    members = _members(shared, fp_b, "any-member", {fp_a: "ada"})
    assert members == {fp_a: "ada", fp_b: "self", fp_c: "carol"}
    # A stranger's introduction counts for nothing.
    assert fp_c not in _members(shared, fp_b, "any-member", {})


def test_self_only_does_not_honour_a_peers_introduction(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    _, fp_b = install("b")
    _, fp_c = install("c")
    _accept(cache_a, shared, fp_c, "carol")
    assert fp_c not in _members(shared, fp_b, "self-only", {fp_a: "ada"})
    assert _members(shared, fp_a, "self-only")[fp_c] == "carol"


def test_quorum_needs_k_distinct_members(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    cache_d, fp_d = install("d")
    _, fp_b = install("b")
    _, fp_c = install("c")
    seed = {fp_a: "ada", fp_d: "dan"}
    _accept(cache_a, shared, fp_c, "carol")
    assert fp_c not in _members(shared, fp_b, {"quorum": 2}, seed)
    _accept(cache_a, shared, fp_c, "carol", at="2999-01-01T00:00:00Z")  # same signer again
    assert fp_c not in _members(shared, fp_b, {"quorum": 2}, seed)
    _accept(cache_d, shared, fp_c, "carol")
    assert _members(shared, fp_b, {"quorum": 2}, seed)[fp_c] == "carol"
    with pytest.raises(writers.WritersError):
        _members(shared, fp_b, {"quorum": 0}, seed)
    with pytest.raises(writers.WritersError):
        _members(shared, fp_b, "everyone", seed)


def test_a_chain_of_introductions_resolves_whatever_the_clocks_say(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    _, fp_b = install("b")
    _, fp_e = install("e")
    _accept(cache_c, shared, fp_e, "erin", at="2026-01-01T00:00:00Z")  # C vouches for E first
    _accept(cache_a, shared, fp_c, "carol", at="2026-06-01T00:00:00Z")  # A vouches for C later
    members = _members(shared, fp_b, "any-member", {fp_a: "ada"})
    assert members[fp_c] == "carol" and members[fp_e] == "erin"


def test_a_tampered_or_foreign_introduction_is_ignored(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    _, fp_b = install("b")
    _, fp_c = install("c")
    _, fp_x = install("x")
    intro = _accept(cache_a, shared, fp_c, "carol")
    path = shared / "_store" / "introductions" / f"{intro.id}.json"
    doc = json.loads(path.read_text())
    doc["payload"]["person"] = "mallory"
    path.write_text(json.dumps(doc))
    result = writers.evaluate_introductions(
        shared,
        store_id=STORE,
        own_fingerprint=fp_b,
        acceptance="any-member",
        local_members={fp_a: "ada"},
    )
    assert fp_c not in result.members
    assert [i.reason for i in result.ignored] == ["bad-signature"]
    # a signature that does not match the key it claims
    intro2 = _accept(cache_a, shared, fp_c, "carol", at="2026-02-02T00:00:00Z")
    path2 = shared / "_store" / "introductions" / f"{intro2.id}.json"
    doc2 = json.loads(path2.read_text())
    doc2["public_key"] = writers._b64(install_key.public_key(install("x")[0]))
    path2.write_text(json.dumps(doc2))
    result2 = writers.evaluate_introductions(
        shared,
        store_id=STORE,
        own_fingerprint=fp_b,
        acceptance="any-member",
        local_members={fp_a: "ada"},
    )
    assert fp_c not in result2.members
    assert "key-mismatch" in {i.reason for i in result2.ignored}
    # garbage, a wrong store and a non-object are ignored, never honoured
    intro_dir = shared / "_store" / "introductions"
    (intro_dir / ("0" * 32 + ".json")).write_text("not json")
    (intro_dir / ("1" * 32 + ".json")).write_text("[1, 2]")
    result3 = writers.evaluate_introductions(
        shared,
        store_id="other",
        own_fingerprint=fp_b,
        acceptance="any-member",
        local_members={fp_a: "ada"},
    )
    assert fp_c not in result3.members and fp_x not in result3.members
    assert {i.reason for i in result3.ignored} >= {"malformed", "wrong-store"}


def test_a_genuine_introduction_copied_under_another_name_is_not_honoured(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    _, fp_b = install("b")
    _, fp_c = install("c")
    intro = _accept(cache_a, shared, fp_c, "carol")
    folder = shared / "_store" / "introductions"
    shutil.move(folder / f"{intro.id}.json", folder / ("f" * 32 + ".json"))
    result = writers.evaluate_introductions(
        shared,
        store_id=STORE,
        own_fingerprint=fp_b,
        acceptance="any-member",
        local_members={fp_a: "ada"},
    )
    assert fp_c not in result.members
    assert [i.reason for i in result.ignored] == ["id-mismatch"]


def test_removal_works_the_same_way(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    _, fp_b = install("b")
    _, fp_c = install("c")
    _accept(cache_a, shared, fp_c, "carol", at="2026-01-01T00:00:00Z")
    assert fp_c in _members(shared, fp_b, "any-member", {fp_a: "ada"})
    writers.remove(
        fp_c,
        store_id=STORE,
        store_root=shared,
        context=access.context.cli(),
        config={},
        cache_dir=cache_a,
        at="2026-01-02T00:00:00Z",
    )
    assert fp_c not in _members(shared, fp_b, "any-member", {fp_a: "ada"})
    with pytest.raises(writers.WritersError):
        writers.remove(
            fp_c[:12],
            store_id=STORE,
            store_root=shared,
            context=access.context.cli(),
            config={},
            cache_dir=cache_a,
        )


def test_a_member_of_the_local_set_cannot_be_removed_by_an_introduction(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    _, fp_b = install("b")
    _accept(cache_a, shared, fp_c, "carol", at="2026-01-01T00:00:00Z")
    writers.remove(
        fp_b,
        store_id=STORE,
        store_root=shared,
        context=access.context.cli(),
        config={},
        cache_dir=cache_c,
        at="2026-01-02T00:00:00Z",
    )
    assert fp_b in _members(shared, fp_b, "any-member", {fp_a: "ada"})


def test_members_yaml_is_a_derived_view_nothing_reads(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    _, fp_c = install("c")
    _accept(cache_a, shared, fp_c, "carol")
    writers.write_members_view(shared, _members(shared, fp_a))
    text = (shared / "_store" / "members.yaml").read_text()
    assert text.startswith("# Derived view") and "never read as authority" in text
    assert fp_c in text and "carol" in text
    # editing it changes nothing
    (shared / "_store" / "members.yaml").write_text(
        "members:\n- fingerprint: SHA256:x\n  person: m\n"
    )
    assert _members(shared, fp_a) == {fp_a: "self", fp_c: "carol"}


# -- AC3 and AC4: clone detection --------------------------------------------------------


def test_reordered_sync_is_not_flagged(install: Any, tmp_path: Path) -> None:
    _, fp = install("a")
    cache = tmp_path / "ledger"
    for seq in (3, 1, 2, 9, 40):  # out of order, and with gaps
        assert writers.observe(STORE, fp, seq, f"digest-{seq}", cache_dir=cache).status == "new"
    # the same items arriving again (a second sync pass) are repeats
    for seq in (2, 3, 1):
        assert writers.observe(STORE, fp, seq, f"digest-{seq}", cache_dir=cache).status == "repeat"
    assert not writers.is_held(STORE, fp, cache_dir=cache)
    assert writers.clone_flags(cache_dir=cache) == []


def test_a_same_fingerprint_and_seq_digest_conflict_is_flagged_and_later_items_are_held(
    install: Any, tmp_path: Path
) -> None:
    _, fp = install("a")
    _, other = install("b")
    cache = tmp_path / "ledger"
    writers.observe(STORE, fp, 5, "digest-one", cache_dir=cache)
    writers.observe(STORE, other, 5, "digest-two", cache_dir=cache)  # another key: fine
    assert not writers.is_held(STORE, fp, cache_dir=cache)
    result = writers.observe(STORE, fp, 5, "digest-two", cache_dir=cache)
    assert result.status == "conflict" and result.held
    assert writers.is_held(STORE, fp, cache_dir=cache)
    assert not writers.is_held(STORE, other, cache_dir=cache)
    assert not writers.is_held("elsewhere", fp, cache_dir=cache)
    # a new item from the flagged key is held; the flag is not repeated
    assert writers.observe(STORE, fp, 6, "digest-three", cache_dir=cache).held
    assert [f["fingerprint"] for f in writers.clone_flags(cache_dir=cache)] == [fp]


def test_an_unreadable_clone_ledger_holds_and_refuses(install: Any, tmp_path: Path) -> None:
    _, fp = install("a")
    cache = tmp_path / "ledger"
    writers.observe(STORE, fp, 1, "d", cache_dir=cache)
    ledger = local.ledger("writers_clone_ledger", cache_dir=cache)
    path = next(cache.rglob("writers-clone-ledger.jsonl"))
    path.write_text(path.read_text() + "{broken\n")
    assert ledger is not None
    assert writers.is_held(STORE, fp, cache_dir=cache)
    with pytest.raises(writers.WritersError):
        writers.observe(STORE, fp, 2, "d", cache_dir=cache)


def test_items_under_the_own_key_it_does_not_remember_warn_and_numbering_goes_above(
    install: Any,
) -> None:
    _, fp = install("a")
    report = writers.own_unknown_items(
        STORE, fp, remembered_seqs=[1, 2], observed_seqs=[1, 2, 7, 4]
    )
    assert report.unknown_seqs == (4, 7)
    assert report.warning is not None and fp in report.warning
    assert report.next_seq == 8
    clean = writers.own_unknown_items(STORE, fp, [1, 2], [2])
    assert clean.warning is None and clean.next_seq == 3
    assert writers.next_writer_seq([], []) == 1


# -- first-seen registry ------------------------------------------------------------------


def test_first_seen_keeps_the_first_sighting_and_cleans_the_self_given_label(
    install: Any, tmp_path: Path
) -> None:
    _, fp = install("a")
    cache = tmp_path / "ledger"
    assert writers.note_writer(
        STORE,
        fp,
        label="laptop\x1b[31m\nred",
        introducer="bob",
        cache_dir=cache,
        at="2026-12-01T10:00:00Z",
    )
    assert not writers.note_writer(
        STORE, fp, label="other", cache_dir=cache, at="2026-12-09T10:00:00Z"
    )
    (row,) = writers.sightings(STORE, cache_dir=cache)
    assert row.first_seen == "2026-12-01T10:00:00Z" and row.introducer == "bob"
    assert row.label is not None and "\x1b" not in row.label and "\n" not in row.label
    with pytest.raises(writers.WritersError):
        writers.note_writer(STORE, fp[:12], cache_dir=cache)


# -- AC5: peer answers ---------------------------------------------------------------------


def _peer_setup(tmp_path: Path, peer_fp: str, bob_grant: bool) -> dict[str, Any]:
    (tmp_path / "principals.yaml").write_text(
        "version: 2\n"
        "people:\n  - id: ada\n    label: Ada\n  - id: bob\n    label: Bob\n"
        "installations:\n"
        f'  - fingerprint: "{peer_fp}"\n    label: bobs laptop\n    person: bob\n'
        "    accepted_by: ada\n    valid_from: 2026-01-01T00:00:00Z\n"
    )
    grants = [{"to": "owner", "rights": ["read", "approve"], "on": STORE}]
    if bob_grant:
        grants.append({"to": "person:bob", "rights": ["read", "approve"], "on": STORE})
    return {
        "storage": {"history": "none"},
        "access": {
            "version": 2,
            "operator": "person:ada",
            "stores": {STORE: {"location": STORE}},
            "grants": grants,
        },
    }


def test_a_peer_answer_is_refused_under_a_disagreeing_local_policy_and_shown(
    install: Any, tmp_path: Path
) -> None:
    _, peer = install("peer")
    config = _peer_setup(tmp_path, peer, bob_grant=False)
    answer = writers.peer_answer_honoured(
        peer, store_id=STORE, config=config, knowledge_root=tmp_path, cache_dir=tmp_path / "me"
    )
    assert not answer.honoured
    assert answer.display == "not honoured here" == writers.NOT_HONOURED_TEXT
    config = _peer_setup(tmp_path, peer, bob_grant=True)
    answer = writers.peer_answer_honoured(
        peer, store_id=STORE, config=config, knowledge_root=tmp_path, cache_dir=tmp_path / "me"
    )
    assert answer.honoured and answer.person == "bob"


def test_an_unknown_peer_or_unknown_store_or_single_user_install_is_not_honoured(
    install: Any, tmp_path: Path
) -> None:
    _, peer = install("peer")
    _, stranger = install("stranger")
    config = _peer_setup(tmp_path, peer, bob_grant=True)
    for fp, store, cfg in (
        (stranger, STORE, config),
        (peer, "not-a-store", config),
        (peer, STORE, {}),
    ):
        answer = writers.peer_answer_honoured(
            fp, store_id=store, config=cfg, knowledge_root=tmp_path, cache_dir=tmp_path / "me"
        )
        assert not answer.honoured and answer.display == "not honoured here"


# -- links -----------------------------------------------------------------------------------


def _link_kw(cache: Path, shared: Path) -> dict[str, Any]:
    return {
        "store_id": STORE,
        "store_root": shared,
        "context": access.context.cli(),
        "config": {},
        "cache_dir": cache,
    }


def test_a_link_is_honoured_only_when_both_signatures_verify(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    cache_b, fp_b = install("b")
    link_id = writers.start_link(fp_b, "carol", **_link_kw(cache_a, shared))
    links, ignored = writers.honoured_links(shared, store_id=STORE)
    assert links == [] and [(i.id, i.reason) for i in ignored] == [(link_id, "one-sided")]
    # only the named second party may countersign
    cache_x, _ = install("x")
    with pytest.raises(writers.WritersError):
        writers.countersign_link(link_id, **_link_kw(cache_x, shared))
    done = writers.countersign_link(link_id, **_link_kw(cache_b, shared))
    assert (done.a, done.b, done.person) == (fp_a, fp_b, "carol")
    links, ignored = writers.honoured_links(shared, store_id=STORE)
    assert [(link.id, link.person) for link in links] == [(link_id, "carol")] and ignored == []
    assert writers.honoured_links(shared, store_id="other")[0] == []


def test_a_link_with_a_forged_half_is_not_honoured(install: Any, shared: Path) -> None:
    cache_a, _ = install("a")
    cache_b, fp_b = install("b")
    link_id = writers.start_link(fp_b, "carol", **_link_kw(cache_a, shared))
    writers.countersign_link(link_id, **_link_kw(cache_b, shared))
    path = shared / "_store" / "links" / f"{link_id}.json"
    doc = json.loads(path.read_text())
    doc["b"]["sig"] = doc["a"]["sig"]  # B's half replaced by A's signature
    path.write_text(json.dumps(doc))
    links, ignored = writers.honoured_links(shared, store_id=STORE)
    assert links == [] and [i.reason for i in ignored] == ["bad-signature"]
    doc["statement"]["person"] = "mallory"
    path.write_text(json.dumps(doc))
    assert writers.honoured_links(shared, store_id=STORE)[0] == []
    with pytest.raises(writers.WritersError):
        writers.start_link(fp_b[:10], "carol", **_link_kw(cache_a, shared))
    with pytest.raises(writers.WritersError):
        writers.start_link(install("a")[1], "carol", **_link_kw(cache_a, shared))


def test_link_acts_are_refused_over_http(install: Any, shared: Path) -> None:
    cache_a, _ = install("a")
    _, fp_b = install("b")
    kw = _link_kw(cache_a, shared)
    kw["context"] = access.context.http(("person", "ada"), "client")
    with pytest.raises(writers.WritersRefused):
        writers.start_link(fp_b, "carol", **kw)


# -- CLI and status -----------------------------------------------------------------------------


@pytest.fixture
def knowledge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    return root


def test_writers_accept_with_a_prefix_exits_non_zero_with_the_message(
    knowledge: Path, install: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    _, fp = install("c")
    rc = cli.main(["writers", "accept", fp[:20], "--as", "carol", "--path", str(knowledge)])
    assert rc != 0
    assert "FULL fingerprint" in capsys.readouterr().err
    assert not list((knowledge / "wiki").rglob("*.json"))


def test_writers_list_shows_the_full_fingerprint_and_unverified_and_accept_clears_the_notice(
    knowledge: Path, install: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = tmp_path / "cache"
    assert "New writer" not in format_status(status(knowledge))
    assert status(knowledge)["new_writers"] == []
    assert not cache.exists() or not list(cache.rglob("writers-*")), "status writes nothing"
    _, fp = install("c")
    writers.note_writer(
        STORE,
        fp,
        label="carol-laptop",
        introducer="dan",
        cache_dir=cache,
        at="2026-12-01T10:00:00Z",
    )
    text = format_status(status(knowledge))
    assert f"New writer in store {STORE}" in text
    assert fp in text and "2026-12-01" in text and "carol-laptop (unverified)" in text
    assert "introduced by dan" in text
    assert cli.main(["writers", "list", "--path", str(knowledge)]) == 0
    out = capsys.readouterr().out
    assert fp in out and "(unverified)" in out and "not accepted" in out
    assert cli.main(["writers", "accept", fp, "--as", "carol", "--path", str(knowledge)]) == 0
    capsys.readouterr()
    assert cli.main(["writers", "list", "--path", str(knowledge)]) == 0
    assert "accepted as carol" in capsys.readouterr().out
    assert "New writer" not in format_status(status(knowledge))
    assert cli.main(["writers", "remove", fp, "--path", str(knowledge)]) == 0


def test_status_shows_a_clone_flag(knowledge: Path, install: Any, tmp_path: Path) -> None:
    _, fp = install("c")
    cache = tmp_path / "cache"
    writers.observe(STORE, fp, 1, "one", cache_dir=cache)
    writers.observe(STORE, fp, 1, "two", cache_dir=cache)
    text = format_status(status(knowledge))
    assert "Key in use in two places" in text and fp in text


def test_writers_link_cli_round_trip(
    knowledge: Path,
    install: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, fp_other = install("other")
    assert cli.main(["writers", "link", "--path", str(knowledge)]) == 2
    capsys.readouterr()
    assert cli.main(["writers", "link", fp_other, "--as", "carol", "--path", str(knowledge)]) == 0
    link_id = capsys.readouterr().out.split("Wrote link ")[1].split(";")[0]
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "other"))
    assert cli.main(["writers", "link", "--countersign", link_id, "--path", str(knowledge)]) == 0
    links, _ = writers.honoured_links(knowledge / "wiki", store_id=STORE)
    assert [link.id for link in links] == [link_id]


# -- the removal rule: monotone, order-independent --------------------------------------------


def _remove(cache: Path, shared: Path, fingerprint: str, at: str) -> None:
    writers.remove(
        fingerprint,
        store_id=STORE,
        store_root=shared,
        context=access.context.cli(),
        config={},
        cache_dir=cache,
        at=at,
    )


def _write_accept_by(cache: Path, shared: Path, fingerprint: str, person: str, at: str) -> None:
    """A valid signed ``accept`` written without the API's re-evaluation (a removed writer's)."""
    own = install_key.installation_id(cache)[1]
    payload = writers._introduction_payload("accept", STORE, fingerprint, person, own, at)
    canonical = writers._canonical(payload)
    pub, sig = writers._sign(writers.INTRODUCTION_DOMAIN, canonical, cache)
    writers._put_new(
        shared,
        f"_store/introductions/{writers._record_id(canonical)}.json",
        {"payload": payload, "public_key": writers._b64(pub), "sig": writers._b64(sig)},
    )


def _write_remove_by(cache: Path, shared: Path, fingerprint: str, at: str) -> None:
    """A valid signed ``remove`` the writing API would refuse (an installation removing itself)."""
    own = install_key.installation_id(cache)[1]
    payload = writers._introduction_payload("remove", STORE, fingerprint, None, own, at)
    canonical = writers._canonical(payload)
    pub, sig = writers._sign(writers.INTRODUCTION_DOMAIN, canonical, cache)
    writers._put_new(
        shared,
        f"_store/introductions/{writers._record_id(canonical)}.json",
        {"payload": payload, "public_key": writers._b64(pub), "sig": writers._b64(sig)},
    )


def test_self_removal_is_out_stable_and_unaffected_by_an_unrelated_introduction(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    _, fp_e = install("e")
    _accept(cache_a, shared, fp_c, "carol", at="2026-01-01T00:00:00Z")
    _write_remove_by(cache_c, shared, fp_c, "2026-01-02T00:00:00Z")
    assert fp_c not in _members(shared, fp_a)
    _accept(cache_a, shared, fp_e, "erin", at="2026-01-03T00:00:00Z")
    after = _members(shared, fp_a)
    assert fp_c not in after and after[fp_e] == "erin"
    assert _members(shared, fp_a) == after


def test_mutual_removal_of_two_non_seed_members_removes_both_deterministically(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    cache_d, fp_d = install("d")
    _accept(cache_a, shared, fp_c, "carol", at="2026-01-01T00:00:00Z")
    _accept(cache_a, shared, fp_d, "dan", at="2026-01-01T00:00:01Z")
    _remove(cache_c, shared, fp_d, "2026-01-02T00:00:00Z")
    _remove(cache_d, shared, fp_c, "2026-01-02T00:00:01Z")
    first = _members(shared, fp_a)
    assert fp_c not in first and fp_d not in first
    assert _members(shared, fp_a) == first == {fp_a: "self"}


def test_a_later_accept_readmits_after_a_remove(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    _, fp_c = install("c")
    _accept(cache_a, shared, fp_c, "carol", at="2026-01-01T00:00:00Z")
    _remove(cache_a, shared, fp_c, "2026-01-02T00:00:00Z")
    assert fp_c not in _members(shared, fp_a)
    _accept(cache_a, shared, fp_c, "carol", at="2026-01-03T00:00:00Z")
    assert _members(shared, fp_a)[fp_c] == "carol"


def test_a_removal_by_a_writer_who_was_later_removed_is_ignored(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    cache_d, fp_d = install("d")
    _accept(cache_a, shared, fp_c, "carol", at="2026-01-01T00:00:00Z")
    _accept(cache_a, shared, fp_d, "dan", at="2026-01-01T00:00:01Z")
    _remove(cache_d, shared, fp_c, "2026-01-02T00:00:00Z")  # dan removes carol
    assert fp_c not in _members(shared, fp_a)
    _remove(cache_a, shared, fp_d, "2026-01-03T00:00:00Z")  # then ada removes dan
    members = _members(shared, fp_a)
    assert fp_d not in members and members[fp_c] == "carol"
    _remove(cache_a, shared, fp_c, "2026-01-04T00:00:00Z")  # re-signed by a current member
    assert fp_c not in _members(shared, fp_a)


def test_a_remove_signed_after_the_signers_own_removal_is_ignored_even_backdated(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    _, fp_d = install("d")
    _, fp_e = install("e")
    for fp, person in ((fp_c, "carol"), (fp_d, "dan"), (fp_e, "erin")):
        _accept(cache_a, shared, fp, person, at="2026-01-01T00:00:00Z")
    _remove(cache_a, shared, fp_c, "2026-01-05T00:00:00Z")  # ada removes carol
    assert fp_c not in _members(shared, fp_a)
    _accept(cache_a, shared, fp_c, "carol", at="2026-01-06T00:00:00Z")  # admitted again
    # carol, removed once, signs a later removal and a backdated one
    _write_remove_by(cache_c, shared, fp_d, "2026-01-09T00:00:00Z")
    _write_remove_by(cache_c, shared, fp_e, "2026-01-03T00:00:00Z")
    members = _members(shared, fp_a)
    assert fp_d in members and fp_e in members and members[fp_c] == "carol"


def test_a_planted_extreme_date_cannot_stop_a_member_acting(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    cache_x, fp_x = install("x")
    _, fp_c = install("c")
    _write_remove_by(cache_x, shared, fp_c, "9999-12-31T23:59:59.999999Z")  # a stranger's
    _accept(cache_a, shared, fp_c, "carol")
    assert fp_c in _members(shared, fp_a)
    removal = writers.remove(
        fp_c,
        store_id=STORE,
        store_root=shared,
        context=access.context.cli(),
        config={},
        cache_dir=cache_a,
    )
    assert removal.effective and fp_c not in _members(shared, fp_a)


def test_an_accepted_writer_cannot_make_itself_unremovable_with_a_2999_self_accept(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    _accept(cache_a, shared, fp_c, "carol", at="2026-01-01T00:00:00Z")
    _accept(cache_c, shared, fp_c, "carol", at="2999-12-31T23:59:59.999999Z")  # self-accept
    assert fp_c in _members(shared, fp_a)
    removal = writers.remove(
        fp_c,
        store_id=STORE,
        store_root=shared,
        context=access.context.cli(),
        config={},
        cache_dir=cache_a,
    )
    assert removal.effective and fp_c not in _members(shared, fp_a)
    # an accept cannot be dated after that removal, so it is refused, not written
    with pytest.raises(writers.WritersRefused, match="dated too late"):
        _accept(cache_a, shared, fp_c, "carol")
    assert fp_c not in _members(shared, fp_a)


def test_a_cycle_removal_does_not_remove_a_third_party_on_a_removed_writers_authority(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    cache_x, fp_x = install("x")
    cache_y, fp_y = install("y")
    _, fp_z = install("z")
    for fp, person in ((fp_x, "xan"), (fp_y, "yan"), (fp_z, "zed")):
        _accept(cache_a, shared, fp, person, at="2026-01-01T00:00:00Z")
    _remove(cache_x, shared, fp_y, "2026-01-02T00:00:00Z")
    _remove(cache_y, shared, fp_x, "2026-01-02T00:00:01Z")
    _remove(cache_y, shared, fp_z, "2026-01-02T00:00:02Z")  # y, being removed, removes z
    members = _members(shared, fp_a)
    assert fp_x not in members and fp_y not in members and members[fp_z] == "zed"


def test_the_result_does_not_depend_on_listing_order(
    install: Any, shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import random

    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    cache_d, fp_d = install("d")
    _, fp_e = install("e")
    _accept(cache_a, shared, fp_c, "carol", at="2026-01-01T00:00:00Z")
    _accept(cache_a, shared, fp_d, "dan", at="2026-01-01T00:00:01Z")
    _accept(cache_c, shared, fp_e, "erin", at="2026-01-02T00:00:00Z")
    _remove(cache_d, shared, fp_c, "2026-01-03T00:00:00Z")
    _remove(cache_a, shared, fp_d, "2026-01-04T00:00:00Z")
    expected = _members(shared, fp_a)
    real = writers._list_records
    for seed in range(5):

        def shuffled(root: Any, directory: str, _seed: int = seed) -> Any:
            rows = list(real(root, directory))
            random.Random(_seed).shuffle(rows)
            return rows

        monkeypatch.setattr(writers, "_list_records", shuffled)
        assert _members(shared, fp_a) == expected


def test_accept_and_remove_rewrite_the_derived_members_view(
    knowledge: Path, install: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    _, fp = install("c")
    view = knowledge / "wiki" / "_store" / "members.yaml"
    assert cli.main(["writers", "accept", fp, "--as", "carol", "--path", str(knowledge)]) == 0
    text = view.read_text()
    assert fp in text and "carol" in text and "never read as authority" in text
    assert cli.main(["writers", "remove", fp, "--path", str(knowledge)]) == 0
    assert fp not in view.read_text()


def test_countersigning_a_link_that_changed_underneath_is_refused_not_a_traceback(
    install: Any, shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_a, _ = install("a")
    cache_b, fp_b = install("b")
    link_id = writers.start_link(fp_b, "carol", **_link_kw(cache_a, shared))
    real = writers._read_json
    monkeypatch.setattr(
        writers,
        "_read_json",
        lambda root, name: (
            lambda got: (got[0], "stale-version") if isinstance(got, tuple) else got
        )(real(root, name)),
    )
    with pytest.raises(writers.WritersRefused, match="changed while"):
        writers.countersign_link(link_id, **_link_kw(cache_b, shared))


# -- dating, store resolution and seeds -----------------------------------------------------------


def test_an_accept_and_a_remove_in_the_same_second_still_order_as_made(
    install: Any, shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    frozen = datetime(2026, 12, 13, 9, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(writers, "_utcnow", lambda: frozen)
    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    _, fp_e = install("e")
    for _ in range(4):  # the id of each payload differs, so a coin flip would show quickly
        first = _accept(cache_a, shared, fp_c)
        second = writers.remove(
            fp_c,
            store_id=STORE,
            store_root=shared,
            context=access.context.cli(),
            config={},
            cache_dir=cache_a,
        )
        assert writers._parse_at(second.at) > writers._parse_at(first.at)
        assert fp_c not in _members(shared, fp_a)
    third = _accept(cache_a, shared, fp_c)
    assert writers._parse_at(third.at) > writers._parse_at(second.at) and third.effective
    assert _members(shared, fp_a)[fp_c] == "carol"
    assert fp_e not in _members(shared, fp_a)


def test_a_remove_wins_over_a_future_dated_accept(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    _, fp_c = install("c")
    _accept(cache_a, shared, fp_c, at="2999-01-01T00:00:00Z")  # a skewed clock
    assert fp_c in _members(shared, fp_a)
    removal = writers.remove(
        fp_c,
        store_id=STORE,
        store_root=shared,
        context=access.context.cli(),
        config={},
        cache_dir=cache_a,
    )
    assert writers._parse_at(removal.at) > writers._parse_at("2999-01-01T00:00:00Z")
    assert fp_c not in _members(shared, fp_a)


def test_a_store_the_policy_does_not_describe_is_refused_and_nothing_is_written(
    install: Any, shared: Path, tmp_path: Path
) -> None:
    cache_a, _ = install("a")
    _, fp_c = install("c")
    config = {
        "access": {
            "version": 2,
            "operator": "person:ada",
            "stores": {STORE: {"location": STORE}},
            "grants": [{"to": "owner", "rights": ["read", "manage-identities"], "on": STORE}],
        }
    }
    with pytest.raises(writers.WritersRefused, match="not described"):
        writers.accept(
            fp_c,
            "carol",
            store_id="elsewhere",
            store_root=shared,
            context=access.context.cli(),
            config=config,
            knowledge_root=tmp_path,
            cache_dir=cache_a,
        )
    with pytest.raises(writers.WritersRefused, match="not described"):
        writers.store_root_for("elsewhere", config, tmp_path)
    assert not list(shared.rglob("*"))
    assert writers.store_location("elsewhere", {}) == "elsewhere"  # single-user: the id


def test_writers_cli_refuses_an_undescribed_store_under_a_policy(
    knowledge: Path, install: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    (knowledge / "athenaeum.yaml").write_text(
        "access:\n  version: 2\n  operator: person:ada\n  stores:\n"
        f"    {STORE}: {{location: {STORE}}}\n  grants:\n"
        f"    - {{to: owner, rights: [read, manage-identities], on: {STORE}}}\n"
    )
    _, fp = install("c")
    rc = cli.main(
        ["writers", "accept", fp, "--as", "carol", "--store", "other", "--path", str(knowledge)]
    )
    assert rc == 1 and "not described" in capsys.readouterr().err
    assert not list((knowledge / "wiki").rglob("*.json"))


def test_remove_of_this_installation_or_a_registry_installation_is_refused(
    knowledge: Path, install: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.access import install_key as ik

    own = ik.installation_id(tmp_path / "cache")[1]
    _, listed = install("listed")
    (knowledge / "principals.yaml").write_text(
        "version: 2\n"
        "people:\n  - id: bob\n    label: Bob\n"
        "installations:\n"
        f'  - fingerprint: "{listed}"\n    label: laptop\n    person: bob\n'
        "    accepted_by: bob\n    valid_from: 2026-01-01T00:00:00Z\n"
    )
    for fp, who in ((own, "this installation"), (listed, "principals registry")):
        rc = cli.main(["writers", "remove", fp, "--path", str(knowledge)])
        err = capsys.readouterr()
        assert rc == 1 and who in err.err and "cannot be removed" in err.err
        assert "Removed" not in err.out
    assert not list((knowledge / "wiki").rglob("introductions/*.json"))


FAR = "2999-12-31T23:59:59.999999Z"


def _puppet(install: Any, shared: Path, removal_at: str) -> Any:
    """A accepts I and T, removes I; removed I accepts a puppet S, which removes T."""
    cache_a, fp_a = install("a")
    cache_i, fp_i = install("i")
    cache_s, fp_s = install("s")
    _, fp_t = install("t")
    _accept(cache_a, shared, fp_i, "ivy", at="2026-01-01T00:00:00Z")
    _accept(cache_a, shared, fp_t, "tom", at="2026-01-01T00:00:01Z")
    _remove(cache_a, shared, fp_i, "2026-01-02T00:00:00Z")
    _write_accept_by(cache_i, shared, fp_s, "sam", "2026-01-03T00:00:00Z")
    _write_remove_by(cache_s, shared, fp_t, removal_at)
    return cache_a, fp_a, fp_i, fp_s, fp_t


def test_a_removed_writers_puppet_cannot_remove_a_member(install: Any, shared: Path) -> None:
    _, fp_a, fp_i, fp_s, fp_t = _puppet(install, shared, "2026-01-04T00:00:00Z")
    members = _members(shared, fp_a)
    assert members[fp_t] == "tom" and fp_i not in members and fp_s not in members


def test_a_member_can_be_removed_and_readmitted_despite_a_puppets_far_dated_removal(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a, _, _, fp_t = _puppet(install, shared, FAR)
    assert _members(shared, fp_a)[fp_t] == "tom"
    _remove(cache_a, shared, fp_t, "2026-02-01T00:00:00Z")
    assert fp_t not in _members(shared, fp_a)
    again = _accept(cache_a, shared, fp_t, "tom")  # dated now, after the honoured remove
    assert again.effective and _members(shared, fp_a)[fp_t] == "tom"


def test_removing_a_puppet_whose_accept_is_far_dated_still_removes_it(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    cache_i, fp_i = install("i")
    _, fp_s = install("s")
    _accept(cache_a, shared, fp_i, "ivy", at="2026-01-01T00:00:00Z")
    _write_accept_by(cache_i, shared, fp_s, "sam", FAR)
    assert _members(shared, fp_a)[fp_s] == "sam"
    removal = writers.remove(
        fp_s,
        store_id=STORE,
        store_root=shared,
        context=access.context.cli(),
        config={},
        cache_dir=cache_a,
    )
    assert removal.effective and fp_s not in _members(shared, fp_a)
    _remove(cache_a, shared, fp_i, "2026-02-01T00:00:00Z")
    _accept(cache_a, shared, fp_i, "ivy", at="2026-03-01T00:00:00Z")  # ivy is back
    assert fp_s not in _members(shared, fp_a)


def test_re_accepting_a_key_under_its_earlier_name_is_reported_truthfully(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    _, fp_c = install("c")
    _accept(cache_a, shared, fp_c, "carol")
    _accept(cache_a, shared, fp_c, "dan")
    third = _accept(cache_a, shared, fp_c, "carol")
    assert third.effective and _members(shared, fp_a)[fp_c] == "carol"
