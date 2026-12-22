# SPDX-License-Identifier: Apache-2.0
"""First-seen writers, deliberate acceptance and clone detection (athenaeum#3301).

One obviously named test per acceptance criterion, then the edges: tampered records,
quorum, removal, links, the CLI and the status notice. Two cache directories stand for two
installations; one directory stands for the shared store they both write to.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access, cli
from athenaeum.access import install_key, writers
from athenaeum.access.vocab import Channel
from athenaeum.status import format_status, status
from athenaeum.storage import DEFAULT_ADAPTER_NAME, dir_view, local

STORE = DEFAULT_ADAPTER_NAME


def _ks(root: Path) -> Any:
    """The open store over the knowledge root, for ``status`` (it reads its own config)."""
    from athenaeum import storage

    return storage.facade_for(root, {"storage": {"history": "none"}})


@pytest.fixture(autouse=True)
def _fresh_locations() -> Any:
    local._reset_store_locations()
    yield
    local._reset_store_locations()


@pytest.fixture
def install(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """``install("a")`` -> (cache dir, full fingerprint) of a distinct installation.

    The caches live outside ``tmp_path``: a test's store root is declared a store location,
    and a machine-local folder inside one is refused.
    """
    base = tmp_path_factory.mktemp("installs")

    def make(name: str) -> tuple[Path, str]:
        cache = base / name
        return cache, install_key.installation_id(cache)[1]

    return make


@pytest.fixture
def shared(tmp_path: Path) -> Path:
    """The shared store: a git repository, whose history orders the introductions."""
    root = tmp_path / "shared-store"
    root.mkdir()
    _git_init(root)
    return root


def _git_init(root: Path) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.org"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)


def _commit_all(root: Path, message: str = "arrived") -> None:
    """What a push does to the store's history: the files written so far enter it."""
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", message], check=True)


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
    install: Any, shared: Path, tmp_path: Path, open_test_store: Any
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
            store=open_test_store(tmp_path),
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
        store=open_test_store(tmp_path),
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
    writers.write_members_view(dir_view(shared), _members(shared, fp_a))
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
    install: Any, tmp_path: Path, open_test_store: Any
) -> None:
    _, peer = install("peer")
    config = _peer_setup(tmp_path, peer, bob_grant=False)
    answer = writers.peer_answer_honoured(
        peer,
        store_id=STORE,
        config=config,
        store=open_test_store(tmp_path),
        cache_dir=tmp_path.with_name(tmp_path.name + "-me"),
    )
    assert not answer.honoured
    assert answer.display == "not honoured here" == writers.NOT_HONOURED_TEXT
    config = _peer_setup(tmp_path, peer, bob_grant=True)
    answer = writers.peer_answer_honoured(
        peer,
        store_id=STORE,
        config=config,
        store=open_test_store(tmp_path),
        cache_dir=tmp_path.with_name(tmp_path.name + "-me"),
    )
    assert answer.honoured and answer.person == "bob"


def test_an_unknown_peer_or_unknown_store_or_single_user_install_is_not_honoured(
    install: Any, tmp_path: Path, open_test_store: Any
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
            fp,
            store_id=store,
            config=cfg,
            store=open_test_store(tmp_path),
            cache_dir=tmp_path.with_name(tmp_path.name + "-me"),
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
    _git_init(root)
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
    assert "New writer" not in format_status(status(_ks(knowledge)))
    assert status(_ks(knowledge))["new_writers"] == []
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
    text = format_status(status(_ks(knowledge)))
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
    assert "New writer" not in format_status(status(_ks(knowledge)))
    assert cli.main(["writers", "remove", fp, "--path", str(knowledge)]) == 0


def test_status_shows_a_clone_flag(knowledge: Path, install: Any, tmp_path: Path) -> None:
    _, fp = install("c")
    cache = tmp_path / "cache"
    writers.observe(STORE, fp, 1, "one", cache_dir=cache)
    writers.observe(STORE, fp, 1, "two", cache_dir=cache)
    text = format_status(status(_ks(knowledge)))
    assert "Key in use in two places" in text and fp in text


def test_writers_link_cli_round_trip(
    knowledge: Path,
    install: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache_other, fp_other = install("other")
    assert cli.main(["writers", "link", "--path", str(knowledge)]) == 2
    capsys.readouterr()
    assert cli.main(["writers", "link", fp_other, "--as", "carol", "--path", str(knowledge)]) == 0
    link_id = capsys.readouterr().out.split("Wrote link ")[1].split(";")[0]
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_other))
    assert cli.main(["writers", "link", "--countersign", link_id, "--path", str(knowledge)]) == 0
    links, _ = writers.honoured_links(knowledge / "wiki", store_id=STORE)
    assert [link.id for link in links] == [link_id]


# -- the removal rule: the store's history orders it --------------------------------------------


def _remove(cache: Path, shared: Path, fingerprint: str, at: str | None = None) -> None:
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
        dir_view(shared),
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
        dir_view(shared),
        f"_store/introductions/{writers._record_id(canonical)}.json",
        {"payload": payload, "public_key": writers._b64(pub), "sig": writers._b64(sig)},
    )


@pytest.mark.parametrize("at", ["2999-12-31T23:59:59.999999Z", "9999-12-31T23:59:59.999999Z"])
def test_a_max_dated_introduction_from_a_stranger_cannot_block_a_removal(
    install: Any, shared: Path, at: str
) -> None:
    cache_a, fp_a = install("a")
    cache_x, _ = install("x")  # a signer nobody honours
    _, fp_c = install("c")
    _accept(cache_a, shared, fp_c, "carol")
    _write_accept_by(cache_x, shared, fp_c, "carol", at)  # valid signature, far-future date
    _commit_all(shared)
    _remove(cache_a, shared, fp_c)  # must not raise OverflowError
    assert fp_c not in _members(shared, fp_a, "any-member")
    if at.startswith("9999"):  # beyond the accepted dates: ignored, a clean refusal, no crash
        with pytest.raises(writers.WritersRefused):
            _accept(cache_a, shared, fp_c, "carol", at=at)
    else:
        _accept(cache_a, shared, fp_c, "carol", at=at)
        assert _members(shared, fp_a, "any-member")[fp_c] == "carol"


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


def test_a_store_the_policy_does_not_describe_is_refused_and_nothing_is_written(
    install: Any, shared: Path, tmp_path: Path, open_test_store: Any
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
            store=open_test_store(tmp_path),
            cache_dir=cache_a,
        )
    with pytest.raises(writers.WritersRefused, match="not described"):
        writers.store_root_for("elsewhere", config, open_test_store(tmp_path))
    assert not [p for p in shared.rglob("*") if ".git" not in p.parts]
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


def _members_of(shared: Path, fp_a: str) -> dict[str, str]:
    return _members(shared, fp_a)


def test_records_pushed_before_a_removal_stay_honoured_and_later_ones_are_held(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    _, fp_e = install("e")
    _, fp_f = install("f")
    _accept(cache_a, shared, fp_c, "carol")
    _accept(cache_c, shared, fp_e, "erin")  # carol pushed this before her removal
    _remove(cache_a, shared, fp_c)
    members = _members(shared, fp_a)
    assert fp_c not in members and members[fp_e] == "erin"
    _write_accept_by(cache_c, shared, fp_f, "fay", "2026-01-01T00:00:00Z")  # pushed after
    _commit_all(shared)
    members = _members(shared, fp_a)
    assert fp_f not in members and members[fp_e] == "erin" and fp_c not in members


def test_a_backdated_record_pushed_after_a_removal_is_ignored(install: Any, shared: Path) -> None:
    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    _, fp_e = install("e")
    _, fp_g = install("g")
    _accept(cache_a, shared, fp_c, "carol")
    _accept(cache_a, shared, fp_e, "erin")
    _remove(cache_a, shared, fp_c)
    # carol's key signs after her removal, dating its records long before it
    _write_accept_by(cache_c, shared, fp_g, "gus", "2001-01-01T00:00:00Z")
    _write_remove_by(cache_c, shared, fp_e, "2001-01-01T00:00:00Z")
    _commit_all(shared)
    members = _members(shared, fp_a)
    assert fp_g not in members and members[fp_e] == "erin"


def test_a_removed_writer_cannot_remove_or_accept_anyone_afterwards(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    _, fp_d = install("d")
    _, fp_e = install("e")
    _accept(cache_a, shared, fp_c, "carol")
    _accept(cache_a, shared, fp_d, "dan")
    _remove(cache_a, shared, fp_c)
    _write_remove_by(cache_c, shared, fp_d, _now_at())
    _write_accept_by(cache_c, shared, fp_e, "erin", _now_at())
    _commit_all(shared)
    members = _members(shared, fp_a)
    assert members[fp_d] == "dan" and fp_e not in members and fp_c not in members
    # the introductions of a removed writer are listed as ignored only by being unused;
    # a current member re-admits it and its later records count again
    _accept(cache_a, shared, fp_c, "carol")
    _write_accept_by(cache_c, shared, fp_e, "erin", _now_at())
    _commit_all(shared)
    assert _members(shared, fp_a)[fp_e] == "erin"


def _now_at() -> str:
    return writers._at_now()


def test_records_that_arrive_in_the_commit_with_a_removal_are_not_honoured(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    cache_c, fp_c = install("c")
    _, fp_e = install("e")
    _accept(cache_a, shared, fp_c, "carol")
    _write_accept_by(cache_c, shared, fp_e, "erin", _now_at())
    _write_remove_by(cache_a, shared, fp_c, _now_at())
    _commit_all(shared)  # one push carries both
    assert fp_e not in _members(shared, fp_a) and fp_c not in _members(shared, fp_a)


def test_a_removal_is_committed_to_the_store_history(install: Any, shared: Path) -> None:
    cache_a, _ = install("a")
    _, fp_c = install("c")
    _accept(cache_a, shared, fp_c, "carol")
    _remove(cache_a, shared, fp_c)
    log = subprocess.run(
        ["git", "-C", str(shared), "log", "--format=%s"], capture_output=True, text=True
    ).stdout.splitlines()
    assert log[0] == f"writers: remove {fp_c}" and log[1] == f"writers: accept {fp_c}"
    assert (
        subprocess.run(
            ["git", "-C", str(shared), "status", "--porcelain", "--", "_store/introductions"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        == ""
    )


def test_a_store_without_history_refuses_a_removal_and_writes_nothing(
    install: Any, tmp_path: Path
) -> None:
    plain = tmp_path / "plain-store"
    plain.mkdir()
    cache_a, fp_a = install("a")
    _, fp_c = install("c")
    _accept(cache_a, plain, fp_c, "carol")
    with pytest.raises(writers.WritersRefused, match="no git history"):
        _remove(cache_a, plain, fp_c)
    assert _members(plain, fp_a)[fp_c] == "carol"
    assert len(list((plain / "_store" / "introductions").glob("*.json"))) == 1


def test_the_command_tells_the_operator_to_revoke_push_access(
    knowledge: Path, install: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    _, fp = install("c")
    assert cli.main(["writers", "accept", fp, "--as", "carol", "--path", str(knowledge)]) == 0
    capsys.readouterr()
    assert cli.main(["writers", "remove", fp, "--path", str(knowledge)]) == 0
    out = capsys.readouterr().out
    assert "Revoke its push access" in out and "before running" in out


def test_re_accepting_a_key_under_its_earlier_name_is_reported_truthfully(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    _, fp_c = install("c")
    _accept(cache_a, shared, fp_c, "carol")
    _accept(cache_a, shared, fp_c, "dan")
    third = _accept(cache_a, shared, fp_c, "carol")
    assert third.effective and _members(shared, fp_a)[fp_c] == "carol"


def _push(
    root: Path, cache: Path, action: str, fingerprint: str, person: str | None = None
) -> None:
    """One signed record, written without the API's checks and committed on its own."""
    if action == "accept":
        assert person is not None
        _write_accept_by(cache, root, fingerprint, person, _now_at())
    else:
        _write_remove_by(cache, root, fingerprint, _now_at())
    _commit_all(root, f"{action} {fingerprint[-6:]}")


def test_a_removal_wins_over_the_targets_accept_in_the_same_batch(
    install: Any, shared: Path
) -> None:
    cache_s, fp_s = install("s")
    cache_x, fp_x = install("x")
    _, fp_y = install("y")
    _, fp_z = install("z")
    # nothing is committed, so every record lands in one batch (a squash or shallow clone)
    _write_accept_by(cache_s, shared, fp_x, "xan", _now_at())
    _write_accept_by(cache_x, shared, fp_y, "yan", _now_at())
    _write_remove_by(cache_s, shared, fp_x, _now_at())
    _write_accept_by(cache_x, shared, fp_z, "zed", _now_at())
    members = _members(shared, fp_s)
    assert fp_x not in members and fp_z not in members


def test_a_target_accepted_and_removed_in_one_commit_is_not_honoured(
    install: Any, shared: Path
) -> None:
    cache_s, fp_s = install("s")
    _, fp_x = install("x")
    _write_accept_by(cache_s, shared, fp_x, "xan", _now_at())
    _write_remove_by(cache_s, shared, fp_x, _now_at())
    _commit_all(shared)
    assert fp_x not in _members(shared, fp_s)


def test_an_accept_queued_before_a_removal_does_not_return_the_key_when_released(
    install: Any, shared: Path
) -> None:
    cache_s, fp_s = install("s")
    cache_w, fp_w = install("w")
    _, fp_x = install("x")
    _push(shared, cache_s, "accept", fp_x, "xan")
    _push(shared, cache_w, "accept", fp_x, "xan")  # w is not a member yet: queued
    _push(shared, cache_s, "remove", fp_x)
    _push(shared, cache_s, "accept", fp_w, "wes")  # releases w's earlier accept
    members = _members(shared, fp_s)
    assert members.get(fp_w) == "wes" and fp_x not in members
    _push(shared, cache_s, "accept", fp_x, "xan")  # a new accept after the removal re-admits
    assert _members(shared, fp_s)[fp_x] == "xan"


def test_a_shallow_clone_refuses_to_order_a_removal(
    install: Any, shared: Path, tmp_path: Path
) -> None:
    cache_s, fp_s = install("s")
    cache_x, fp_x = install("x")
    _, fp_y = install("y")
    _, fp_z = install("z")
    _push(shared, cache_s, "accept", fp_x, "xan")
    _push(shared, cache_x, "accept", fp_y, "yan")
    _push(shared, cache_s, "remove", fp_x)
    _push(shared, cache_x, "accept", fp_z, "zed")
    full = _members(shared, fp_s)
    assert fp_x not in full and fp_z not in full
    assert full[fp_y] == "yan", "what x pushed before its removal stays honoured"
    clone = _shallow_clone(shared, tmp_path)
    with pytest.raises(writers.WritersRefused, match="shallow"):
        _members(clone, fp_s)
    with pytest.raises(writers.WritersRefused, match="shallow"):
        _remove(cache_s, clone, fp_y)
    assert len(list((clone / "_store" / "introductions").glob("*.json"))) == 4
    subprocess.run(["git", "-C", str(clone), "fetch", "-q", "--unshallow"], check=True)
    assert _members(clone, fp_s) == full


def _shallow_clone(shared: Path, tmp_path: Path) -> Path:
    clone = tmp_path / "shallow-clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{shared}", str(clone)], check=True
    )
    _git_config(clone)
    return clone


def _git_config(root: Path) -> None:
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.org"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)


def _head(root: Path) -> str:
    out = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    )
    return out.stdout.strip()


def test_an_accept_on_a_shallow_clone_holding_a_removal_refuses_before_writing(
    install: Any, shared: Path, tmp_path: Path
) -> None:
    cache_s, fp_s = install("s")
    cache_x, fp_x = install("x")
    _, fp_y = install("y")
    _, fp_n = install("n")
    _push(shared, cache_s, "accept", fp_x, "xan")
    _push(shared, cache_x, "accept", fp_y, "yan")
    _push(shared, cache_s, "remove", fp_x)
    clone = _shallow_clone(shared, tmp_path)
    intros = clone / "_store" / "introductions"
    before = sorted(p.name for p in intros.glob("*.json"))
    head = _head(clone)
    with pytest.raises(writers.WritersRefused, match="shallow") as exc:
        _accept(cache_s, clone, fp_n, "nan")
    assert "nothing was written" in str(exc.value)
    assert sorted(p.name for p in intros.glob("*.json")) == before, "no record written"
    assert _head(clone) == head, "nothing committed"
    # a shallow clone that holds no removal can still accept
    assert fp_n in {_accept(cache_s, shared, fp_n, "nan").fingerprint}


def test_removing_a_writer_that_is_not_a_member_says_so_and_drops_its_queued_accepts(
    install: Any, shared: Path
) -> None:
    cache_s, fp_s = install("s")
    cache_w, fp_w = install("w")
    _, fp_x = install("x")
    _push(shared, cache_w, "accept", fp_x, "xan")  # w is not a member yet: queued
    gone = writers.remove(
        fp_x,
        store_id=STORE,
        store_root=shared,
        context=access.context.cli(),
        config={},
        cache_dir=cache_s,
    )
    assert gone.was_member is False
    _accept(cache_s, shared, fp_w, "wes")  # releases w's queued accept of x
    assert fp_x not in _members(shared, fp_s), "the removal discarded the queued accept"
    _accept(cache_s, shared, fp_x, "xan")
    member = writers.remove(
        fp_x,
        store_id=STORE,
        store_root=shared,
        context=access.context.cli(),
        config={},
        cache_dir=cache_s,
    )
    assert member.was_member is True


def test_a_vote_cast_before_the_voters_removal_still_counts_toward_a_quorum(
    install: Any, shared: Path
) -> None:
    cache_a, fp_a = install("a")
    cache_b, fp_b = install("b")
    cache_v, fp_v = install("v")
    _, fp_x = install("x")
    seed = {fp_a: "ada", fp_b: "bob"}
    quorum: dict[str, int] = {"quorum": 2}
    _push(shared, cache_a, "accept", fp_v, "val")
    _push(shared, cache_b, "accept", fp_v, "val")
    _push(shared, cache_v, "accept", fp_x, "xan")  # v's vote for x
    _push(shared, cache_a, "remove", fp_v)
    assert fp_v not in _members(shared, fp_a, quorum, seed)
    assert fp_x not in _members(shared, fp_a, quorum, seed)
    _push(shared, cache_b, "accept", fp_x, "xan")  # the second voter: earlier vote stands
    assert _members(shared, fp_a, quorum, seed)[fp_x] == "xan"


def test_the_status_notice_names_the_store_in_the_accept_command(
    knowledge: Path, install: Any, tmp_path: Path
) -> None:
    _, fp = install("c")
    cache = tmp_path / "cache"
    writers.note_writer(
        "other-store", fp, label="c", introducer="dan", cache_dir=cache, at="2026-12-01T10:00:00Z"
    )
    text = format_status(status(_ks(knowledge)))
    assert f"`athenaeum writers accept {fp} --store other-store --as <person>`" in text


def _shallow_store_with_removal(
    install: Any, shared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, str]:
    cache_s, fp_s = install("s")
    cache_x, fp_x = install("x")
    _push(shared, cache_s, "accept", fp_x, "xan")
    _push(shared, cache_s, "remove", fp_x)
    clone = _shallow_clone(shared, tmp_path)
    monkeypatch.setattr(writers, "store_root_for", lambda *a, **k: clone)
    return clone, fp_x


def test_writers_list_shows_the_shallow_refusal_instead_of_a_wrong_list(
    knowledge: Path,
    install: Any,
    shared: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, fp_x = _shallow_store_with_removal(install, shared, tmp_path, monkeypatch)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(install("s")[0]))
    capsys.readouterr()
    rc = cli.main(["writers", "list", "--path", str(knowledge)])
    captured = capsys.readouterr()
    assert rc == 1 and "shallow" in captured.err
    assert "not accepted" not in captured.out


def test_status_shows_the_shallow_refusal_and_does_not_invite_acceptance(
    knowledge: Path,
    install: Any,
    shared: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fp_x = _shallow_store_with_removal(install, shared, tmp_path, monkeypatch)
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    writers.note_writer(STORE, fp_x, label="x", introducer="dan", cache_dir=cache)
    text = format_status(status(_ks(knowledge)))
    assert "shallow" in text and STORE in text
    assert "New writer" not in text


def test_writers_remove_cli_says_when_the_writer_was_not_a_member(
    knowledge: Path, install: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    _, fp = install("c")
    assert cli.main(["writers", "remove", fp, "--path", str(knowledge)]) == 0
    assert "was not a member" in capsys.readouterr().out
