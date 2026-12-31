# SPDX-License-Identifier: Apache-2.0
"""Signing on write and checking on arrival in a separately held store (athenaeum#3300).

Every machine-local file lives under ``tmp_path`` (``ATHENAEUM_CACHE_DIR``); the shared
store is a local bare directory built by the two-clone harness. All people are invented.
"""

from __future__ import annotations

import base64
import contextlib
import gc
import json
import re
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import access, storage, sync_integrate
from athenaeum.access import arrival, install_key, source, writers
from athenaeum.request_context import RequestContext
from athenaeum.storage import Ref
from athenaeum.store_access import StoreDeclaration
from athenaeum.sync_integrate import PageRoot, SyncSettings, integrate_remote
from tests.fixtures.two_clone_harness import Install, git, make_two_clone_harness
from tests.test_sync_integrate import declaration_text

STORE = "shared"
POLICY: dict[str, Any] = {
    "access": {"version": 2, "stores": {STORE: {"location": "raw", "held": True}}}
}
UNHELD: dict[str, Any] = {
    "access": {"version": 2, "stores": {STORE: {"location": "raw", "held": False}}}
}


@pytest.fixture(autouse=True)
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
    return cache_dir


def ctx(request_id: str | None = None) -> RequestContext:
    return replace(access.context.cli(), request_id=request_id)


def stamp(
    config: dict[str, Any] | None = POLICY,
    body: str = "- met on Tuesday\n",
    name: str = "a.md",
    request_id: str | None = None,
) -> str:
    out = source.stamper(config, None).stamp(
        ctx(request_id), Ref("raw", name, location="raw"), body.encode()
    )
    return out.decode()


def me() -> str:
    return install_key.installation_id()[1]


def known_me(fp: str) -> str | None:
    return "ada" if fp == me() else None


def check(text: str, path: str = "raw/a.md", **kw: Any) -> arrival.ArrivalResult:
    kw.setdefault("known", known_me)
    return arrival.check_arrival(
        text, jsonl=path.endswith(".jsonl"), store_id=STORE, path=path, **kw
    )


def signed_block(text: str) -> dict[str, Any]:
    label = source.read_label(text)
    assert label is not None
    return label["signed"]


# -- a label an older release stacked on a note (athenaeum#4151) ---------------------------

NOTE_ENDING_AT_DELIMITER = b"---\nname: x\n---"


def legacy_stacked_item(monkeypatch: pytest.MonkeyPatch) -> str:
    """What the older stamper wrote: it required a line break after the closing delimiter."""
    old = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*\r?\n", re.DOTALL)
    with monkeypatch.context() as patch:
        patch.setattr(source, "match_frontmatter", old.match)
        text = stamp(body=NOTE_ENDING_AT_DELIMITER.decode())
    assert text.endswith("\n---\n\n" + NOTE_ENDING_AT_DELIMITER.decode())
    return text


def test_a_stacked_label_an_older_release_signed_still_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = legacy_stacked_item(monkeypatch)

    assert source.verify_label(text)
    assert check(text).verdict is arrival.Verdict.ACCEPTED


def test_a_rewrite_of_a_stacked_item_does_not_stack_and_still_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = legacy_stacked_item(monkeypatch).encode()

    out = source.stamper(POLICY, None).carry(ctx(), Ref("raw", "a.md"), old, old).decode()

    assert out.startswith("---\nname: x\nathenaeum_source:")
    assert source.verify_label(out)


def test_an_edited_stacked_item_does_not_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    text = legacy_stacked_item(monkeypatch).replace("name: x", "name: y")

    assert not source.verify_label(text)
    assert check(text).verdict is arrival.Verdict.QUARANTINED


# -- signing on write ----------------------------------------------------------------------


def test_an_item_of_a_held_store_carries_a_verifiable_signed_core() -> None:
    text = stamp()
    label = source.read_label(text)
    assert label is not None
    block = label["signed"]
    core = block["core"]
    assert core["store_id"] == STORE == label["store_id"]
    assert core["fingerprint"] == me()  # the full fingerprint
    assert (core["signed_at"], core["content_digest"], core["request_id"]) == (
        label["signed_at"],
        label["content_digest"],
        label["request_id"],
    )
    assert install_key.verify(
        core["fingerprint"],
        base64.b64decode(block["public_key"]),
        arrival.RECORD_DOMAIN + arrival.canonical_core(core),
        base64.b64decode(block["sig"]),
    )


def test_writer_seq_rises_with_each_write_and_is_kept_per_store() -> None:
    seqs = [signed_block(stamp(request_id=f"req_{i}"))["core"]["writer_seq"] for i in range(3)]
    assert seqs == [1, 2, 3]
    assert arrival.next_writer_seq(STORE) == 4
    assert arrival.next_writer_seq("another") == 1


def test_a_jsonl_item_is_signed_too() -> None:
    text = stamp(body='{"record":"batch","schema_version":1}\n{"a":1}\n', name="b.jsonl")
    assert check(text, path="raw/b.jsonl").verdict is arrival.Verdict.ACCEPTED


@pytest.mark.parametrize("config", [None, {}, UNHELD, {"access": {"version": 2}}])
def test_a_store_that_is_not_held_gets_no_signed_block(config: dict[str, Any] | None) -> None:
    label = source.read_label(stamp(config))
    assert label is not None and "signed" not in label


def test_a_revoked_key_writes_the_item_unsigned_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    install_key.revoke_self()
    with caplog.at_level("WARNING"):
        text = stamp()
    label = source.read_label(text)
    assert label is not None and "signed" not in label
    assert "written unsigned" in caplog.text
    assert check(text).verdict is arrival.Verdict.QUARANTINED


def test_a_rewrite_keeps_the_signed_block_as_stored() -> None:
    original = stamp()
    rewritten = source.stamper(POLICY, None).carry(
        ctx(), Ref("raw", "a.md", location="raw"), original.encode(), original.encode()
    )
    assert signed_block(rewritten.decode()) == signed_block(original)


# -- AC1: an unsigned arriving item is quarantined ------------------------------------------


def test_an_unsigned_arriving_item_is_quarantined_and_recorded() -> None:
    result = check("- a note with no label\n")
    assert (result.verdict, result.reason) == (arrival.Verdict.QUARANTINED, "no-label")
    rows = arrival.rows(STORE)
    assert [(r["path"], r["verdict"], r["reason"]) for r in rows] == [
        ("raw/a.md", "quarantined", "no-label")
    ]
    assert arrival.held(STORE, "raw/a.md") == ("quarantined", "no-label")


def test_a_label_without_a_signed_block_is_quarantined() -> None:
    text = stamp(UNHELD)
    assert check(text).reason == "unsigned"


def test_a_tampered_core_is_quarantined_as_a_bad_signature() -> None:
    text = stamp()
    core = signed_block(text)["core"]
    forged = text.replace(f"writer_seq: {core['writer_seq']}", "writer_seq: 99")
    assert forged != text
    assert check(forged).reason == "bad-signature"


def test_a_signature_by_a_key_that_is_not_the_named_fingerprint_is_quarantined() -> None:
    text = stamp()
    other = base64.b64encode(bytes(range(32))).decode()
    pub = signed_block(text)["public_key"]
    assert check(text.replace(pub, other)).reason == "bad-signature"


def test_a_core_that_disagrees_with_its_label_is_quarantined() -> None:
    text = stamp()
    label = source.read_label(text)
    assert label is not None
    other = text.replace(f"request_id: {label['request_id']}\n", "request_id: req_other\n", 1)
    assert other != text
    assert check(other).reason == "core-disagrees-with-label"


def test_a_body_that_does_not_match_the_signed_digest_is_quarantined() -> None:
    text = stamp().replace("Tuesday", "Wednesday")
    assert check(text).reason == "digest-mismatch"


@pytest.mark.parametrize(
    "mangle",
    [
        lambda t: t.replace("sig: ", "sig: !!!"),
        lambda t: t.replace("public_key: ", "public_key: !!!"),
        lambda t: t.replace("signed:", "signed: not-a-mapping\n_x:", 1),
    ],
)
def test_malformed_signed_blocks_are_quarantined_never_a_crash(mangle: Any) -> None:
    assert check(mangle(stamp())).verdict is arrival.Verdict.QUARANTINED


def test_a_non_mapping_label_is_quarantined() -> None:
    assert check("---\nathenaeum_source: just-a-string\n---\n\nbody\n").verdict is (
        arrival.Verdict.QUARANTINED
    )


def test_an_unreadable_ledger_quarantines_and_never_accepts(cache: Path) -> None:
    text = stamp()
    assert check(text).accepted
    ledger_file = cache / "access-arrival.jsonl"
    ledger_file.write_text("this is not json\n")
    result = check(stamp(request_id="req_fresh"), path="raw/b.md")
    assert (result.verdict, result.reason) == (arrival.Verdict.QUARANTINED, "ledger-unreadable")
    assert arrival.held(STORE, "raw/b.md") == ("quarantined", "ledger-unreadable")
    with pytest.raises(arrival.ArrivalError):
        arrival.rows(STORE)


# -- AC2: replays and duplicates are refused ------------------------------------------------


def test_a_signed_core_replayed_into_another_store_is_refused() -> None:
    text = stamp()
    result = arrival.check_arrival(
        text, jsonl=False, store_id="elsewhere", path="raw/a.md", known=known_me
    )
    assert (result.verdict, result.reason) == (arrival.Verdict.REFUSED, "signed-for-another-store")
    assert arrival.rows("elsewhere")[0]["verdict"] == "refused"


def test_a_duplicate_request_id_with_different_content_is_refused() -> None:
    first = stamp(body="- first\n", request_id="req_same")
    second = stamp(body="- second\n", request_id="req_same")
    assert check(first).accepted
    result = check(second, path="raw/b.md")
    assert (result.verdict, result.reason) == (arrival.Verdict.REFUSED, "duplicate-request-id")


def test_an_unrecognised_item_cannot_get_a_recognised_one_refused() -> None:
    squatter = stamp(body="- from a stranger\n", request_id="req_visible")
    genuine = stamp(body="- from a member\n", request_id="req_visible")
    # a stranger's item reusing a visible request id sorts first and is only unrecognised ...
    assert check(squatter, path="raw/a.md", known=lambda fp: None).verdict is (
        arrival.Verdict.UNRECOGNISED
    )
    # ... so it burns nothing: the recognised writer's item is accepted
    assert check(genuine, path="raw/b.md").accepted


def test_a_copy_of_an_item_at_another_path_is_refused_as_a_duplicate() -> None:
    text = stamp()
    assert check(text).accepted
    assert check(text, path="raw/copy.md").verdict is arrival.Verdict.REFUSED


def test_the_same_item_seen_again_is_not_refused_and_keeps_first_seen() -> None:
    text = stamp()
    times = iter(["2026-01-01T00:00:00Z", "2030-01-01T00:00:00Z"])
    first = check(text, blob="b1", clock=lambda: next(times))
    again = check(text, blob="b1", clock=lambda: next(times))
    assert first.accepted and again.accepted
    rows = arrival.rows(STORE)
    assert len(rows) == 1 and rows[0]["first_seen"] == "2026-01-01T00:00:00Z"


def test_a_new_blob_of_the_same_item_keeps_the_first_seen_time() -> None:
    text = stamp()
    times = iter(["2026-01-01T00:00:00Z", "2030-01-01T00:00:00Z"])
    check(text, blob="b1", clock=lambda: next(times))
    assert check(text, blob="b2", clock=lambda: next(times)).accepted
    assert {r["first_seen"] for r in arrival.rows(STORE)} == {"2026-01-01T00:00:00Z"}


def test_an_old_version_seen_again_is_held_again() -> None:
    """A quarantined, then B accepted at the same path, then A again: held() says quarantined."""
    unsigned = "plain text, no label\n"
    assert check(unsigned, blob="b1").verdict is arrival.Verdict.QUARANTINED
    assert check(stamp(), blob="b2").accepted
    assert arrival.held(STORE, "raw/a.md") is None
    assert check(unsigned, blob="b1").verdict is arrival.Verdict.QUARANTINED
    assert arrival.held(STORE, "raw/a.md") == ("quarantined", "no-label")
    # seen once more with nothing in between: no new row
    n = len(arrival.rows(STORE))
    check(unsigned, blob="b1")
    assert len(arrival.rows(STORE)) == n


def test_an_unsigned_item_cannot_burn_a_genuine_request_id() -> None:
    text = stamp(request_id="req_victim")
    forged = "---\nathenaeum_source:\n  request_id: req_victim\n---\n\nbody\n"
    assert check(forged, path="raw/x.md").verdict is arrival.Verdict.QUARANTINED
    assert check(text).accepted


def test_the_envelope_holds_the_core_fields_and_never_the_text() -> None:
    check(stamp(), blob="abc123")
    (row,) = arrival.rows(STORE)
    assert set(row) == {
        "store_id",
        "path",
        "blob",
        "request_id",
        "fingerprint",
        "writer_seq",
        "content_digest",
        "verdict",
        "reason",
        "first_seen",
    }
    assert row["fingerprint"] == me() and row["writer_seq"] == 1
    assert "Tuesday" not in json.dumps(row)


def test_no_time_window_applies_to_signed_at() -> None:
    text = stamp()
    label = source.read_label(text)
    assert label is not None
    # an item signed long ago is as acceptable as one signed now: signed_at is never compared
    assert check(text, clock=lambda: "2099-01-01T00:00:00Z").accepted


# -- who signed ------------------------------------------------------------------------------


def test_an_unknown_signer_is_unrecognised_not_accepted() -> None:
    result = check(stamp(), known=lambda fp: None)
    assert (result.verdict, result.reason) == (arrival.Verdict.UNRECOGNISED, "unknown-installation")
    assert arrival.held(STORE, "raw/a.md") == ("unrecognised", "unknown-installation")


def test_a_known_signer_is_accepted_with_the_person() -> None:
    result = check(stamp())
    assert result.accepted and result.person == "ada"
    assert arrival.held(STORE, "raw/a.md") is None


def test_a_resolver_that_fails_knows_nobody() -> None:
    def boom(fp: str) -> str | None:
        raise RuntimeError("registry down")

    assert check(stamp(), known=boom).verdict is arrival.Verdict.UNRECOGNISED


def test_an_unrecognised_item_is_accepted_once_the_signer_is_admitted() -> None:
    text = stamp()
    check(text, known=lambda fp: None)
    assert check(text).accepted
    assert arrival.held(STORE, "raw/a.md") is None


# -- AC3: citations -------------------------------------------------------------------------


def _citation(core: dict[str, Any], person: str = "ada") -> dict[str, Any]:
    return {
        "request_id": core["request_id"],
        "fingerprint": core["fingerprint"],
        "asserter": {"principal": person, "kind": "self", "authorship": "local-account"},
    }


DOWNGRADED = {"principal": "bo", "kind": "agent-inference", "authorship": "declared"}


def test_a_citation_without_a_retained_core_is_downgraded_to_the_page_signers_inference() -> None:
    core = signed_block(stamp())["core"]
    out = arrival.verify_citation(_citation(core), page_signer="bo", cores={}, known=known_me)
    assert out["asserter"] == DOWNGRADED
    assert out["request_id"] == core["request_id"]


def test_a_citation_backed_by_a_retained_valid_core_is_kept_unchanged() -> None:
    block = signed_block(stamp())
    cite = _citation(block["core"])
    cores = {block["core"]["request_id"]: block}
    assert arrival.verify_citation(cite, page_signer="bo", cores=cores, known=known_me) == cite


def test_a_citation_with_a_tampered_retained_core_is_downgraded() -> None:
    block = signed_block(stamp())
    bad = {**block, "core": {**block["core"], "writer_seq": 41}}
    cores = {block["core"]["request_id"]: bad}
    out = arrival.verify_citation(
        _citation(block["core"]), page_signer="bo", cores=cores, known=known_me
    )
    assert out["asserter"] == DOWNGRADED


def test_a_citation_whose_signer_is_not_the_cited_person_is_downgraded() -> None:
    block = signed_block(stamp())
    cores = {block["core"]["request_id"]: block}
    out = arrival.verify_citation(
        _citation(block["core"], person="cy"), page_signer="bo", cores=cores, known=known_me
    )
    assert out["asserter"] == DOWNGRADED


def test_a_citation_naming_another_fingerprint_is_downgraded() -> None:
    block = signed_block(stamp())
    cores = {block["core"]["request_id"]: block}
    cite = {**_citation(block["core"]), "fingerprint": "SHA256:other"}
    assert (
        arrival.verify_citation(cite, page_signer="bo", cores=cores, known=known_me)["asserter"]
        == DOWNGRADED
    )


@pytest.mark.parametrize("bad", [None, "text", 7, {"request_id": 1}, {}])
def test_a_malformed_citation_is_downgraded_never_a_crash(bad: Any) -> None:
    out = arrival.verify_citation(bad, page_signer="bo", cores={}, known=known_me)
    assert out["asserter"] == DOWNGRADED


def _with_cites(cite: dict[str, Any]) -> str:
    text = stamp(request_id="req_page")
    label = source.read_label(text)
    assert label is not None
    return text.replace("\n  signed:", f"\n  cites:\n  - {json.dumps(cite)}\n  signed:", 1)


def test_arrival_without_retention_downgrades_every_cross_person_citation() -> None:
    cited = signed_block(stamp(request_id="req_cited"))["core"]
    # the page carries a cites list; it is outside the signed core, so the page still verifies
    page = _with_cites(_citation(cited))
    result = check(page, path="raw/page.md")
    assert result.accepted
    (cite,) = result.envelope["citations"]
    assert cite["asserter"] == {**DOWNGRADED, "principal": "ada"}
    assert arrival.load_cores() == {}


def test_arrival_with_retention_keeps_a_citation_backed_by_an_accepted_core() -> None:
    cited_text = stamp(request_id="req_cited", name="c.md")
    cited = signed_block(cited_text)["core"]
    assert check(cited_text, path="raw/c.md", retain_cores=True).accepted
    assert set(arrival.load_cores()) == {"req_cited"}
    page = _with_cites(_citation(cited))
    result = check(page, path="raw/page.md", retain_cores=True)
    assert result.accepted
    assert result.envelope["citations"] == [_citation(cited)]


def test_only_accepted_arrivals_retain_a_core() -> None:
    check(stamp(request_id="req_unknown"), known=lambda fp: None, retain_cores=True)
    assert arrival.load_cores() == {}


def test_an_unreadable_core_file_downgrades_everything(cache: Path) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "access-arrival-cores.jsonl").write_text("garbage\n")
    assert arrival.load_cores() == {}


# -- the checker sync_integrate calls -------------------------------------------------------


def _principals(tmp_path: Path, fingerprint: str) -> dict[str, Any]:
    (tmp_path / "principals.yaml").write_text(
        "version: 2\npeople:\n  - id: ada\n    label: Ada Example\n"
        "installations:\n"
        f'  - fingerprint: "{fingerprint}"\n    label: laptop\n    person: ada\n'
        "    accepted_by: ada\n    valid_from: 2026-01-01T00:00:00Z\n"
    )
    return {"access": {**POLICY["access"], "principals": str(tmp_path / "principals.yaml")}}


def test_the_checker_resolves_signers_through_the_principals_registry(tmp_path: Path) -> None:
    config = _principals(tmp_path, me())
    check_item = arrival.arrival_checker(config, tmp_path, [("", "raw")])
    assert check_item is not None
    text = stamp(config)
    assert check_item("a.md", text.encode(), "blob1") is None
    assert arrival.held(STORE, "a.md") is None
    other = arrival.arrival_checker(
        {"access": {**config["access"], "principals": str(tmp_path / "nobody.yaml")}},
        tmp_path,
        [("", "raw")],
    )
    assert other is not None
    assert other("b.md", stamp(config, request_id="req_b").encode(), None) == (
        "unrecognised",
        "unknown-installation",
    )


def test_no_checker_when_no_surface_is_held(tmp_path: Path) -> None:
    assert arrival.arrival_checker(None, tmp_path, [("", "raw")]) is None
    assert arrival.arrival_checker(UNHELD, tmp_path, [("", "raw")]) is None
    assert arrival.arrival_checker(POLICY, tmp_path, [("", "elsewhere")]) is None


def test_the_checker_picks_the_surface_with_the_longest_directory(tmp_path: Path) -> None:
    check_item = arrival.arrival_checker(POLICY, tmp_path, [("", "pages"), ("raw", "raw")])
    assert check_item is not None
    assert check_item("notes/x.md", b"unsigned\n", None) is None  # the unheld surface
    assert check_item("raw/x.md", b"unsigned\n", None) == ("quarantined", "no-label")


def test_the_checker_quarantines_bytes_that_are_not_text(tmp_path: Path) -> None:
    check_item = arrival.arrival_checker(POLICY, tmp_path, [("", "raw")])
    assert check_item is not None
    assert check_item("x.md", b"\xff\xfe\x00", "b1") == ("quarantined", "not-utf-8")
    assert arrival.held(STORE, "x.md") == ("quarantined", "not-utf-8")


# -- sync_integrate: held arrival items ---------------------------------------------------


def _held_harness(tmp_path: Path, config: dict[str, Any]) -> tuple[Any, SyncSettings]:
    h = make_two_clone_harness(tmp_path / "h", seed={"raw/seed.md": "seed\n"})
    checker = arrival.arrival_checker(config, tmp_path, [("raw", "raw")])
    return h, SyncSettings(page_roots=(PageRoot("wiki"),), arrival=checker, sleep=lambda _s: None)


def _push_item(h: Any, path: str, text: str) -> None:
    h.first.commit(path, text)
    assert h.first.push().ok


def test_an_unsigned_arriving_raw_item_in_a_held_store_is_a_held_arrival_item_on_a_fast_forward(
    tmp_path: Path,
) -> None:
    (tmp_path / "h").mkdir()
    h, settings = _held_harness(tmp_path, POLICY)
    _push_item(h, "raw/people/note.md", "- an unsigned note\n")
    result = integrate_remote(h.second.root, h.second.branch, settings)
    assert result.status == "fast-forward"
    (item,) = result.held
    assert (item.kind, item.reasons, item.path) == (
        "arrival",
        ("quarantined", "no-label"),
        "raw/people/note.md",
    )
    assert item.remote == git(h.second.root, "rev-parse", "HEAD:raw/people/note.md")
    # the bytes still land in the tree: the receiver does not rewrite the shared store
    assert (h.second.root / "raw/people/note.md").read_text() == "- an unsigned note\n"
    assert arrival.held(STORE, "raw/people/note.md") == ("quarantined", "no-label")


def test_the_same_check_runs_on_a_merge(tmp_path: Path) -> None:
    (tmp_path / "h").mkdir()
    h, settings = _held_harness(tmp_path, POLICY)
    _push_item(h, "raw/people/note.md", "- an unsigned note\n")
    h.second.commit("raw/mine.md", "- my own note\n")
    result = integrate_remote(h.second.root, h.second.branch, settings)
    assert result.status == "merged"
    assert [(i.kind, i.path) for i in result.held] == [("arrival", "raw/people/note.md")]
    message = git(h.second.root, "log", "-1", "--format=%B")
    assert "Athenaeum-Held: kind=arrival reason=quarantined,no-label" in message
    assert "unsigned note" not in message


def test_a_signed_item_from_a_known_signer_is_not_held(tmp_path: Path) -> None:
    (tmp_path / "h").mkdir()
    config = _principals(tmp_path, me())
    h = make_two_clone_harness(tmp_path / "h", seed={"raw/seed.md": "seed\n"})
    checker = arrival.arrival_checker(config, tmp_path, [("raw", "raw")])
    settings = SyncSettings(page_roots=(PageRoot("wiki"),), arrival=checker)
    _push_item(h, "raw/people/ok.md", stamp(config))
    assert integrate_remote(h.second.root, h.second.branch, settings).held == ()


def test_a_page_a_record_engine_state_and_a_deletion_are_not_arrival_items(
    tmp_path: Path,
) -> None:
    (tmp_path / "h").mkdir()
    h = make_two_clone_harness(tmp_path / "h", seed={"wiki/old.md": "old\n", "raw/seed.md": "s\n"})
    checker = arrival.arrival_checker(POLICY, tmp_path, [("", "raw")])
    settings = SyncSettings(page_roots=(PageRoot("wiki"),), arrival=checker)
    h.first.commit("wiki/page.md", "a page\n")
    h.first.commit("wiki/_pending_merges.md", "a record\n")
    h.first.commit("raw/_ledger.jsonl", "{}\n")
    h.first.commit("raw/data.txt", "not an item\n")
    git(h.first.root, "rm", "-q", "raw/seed.md")
    git(h.first.root, "commit", "-q", "-m", "delete")
    assert h.first.push().ok
    assert integrate_remote(h.second.root, h.second.branch, settings).held == ()
    assert arrival.rows(STORE) == []


def test_a_store_without_the_held_flag_sees_no_change(tmp_path: Path) -> None:
    (tmp_path / "h").mkdir()
    h, settings = _held_harness(tmp_path, UNHELD)
    assert settings.arrival is None
    _push_item(h, "raw/people/note.md", "- an unsigned note\n")
    assert integrate_remote(h.second.root, h.second.branch, settings).held == ()
    assert arrival.rows(STORE) == []


def _plan_repo_syncs(
    root: Path, config: dict[str, Any]
) -> tuple[sync_integrate.RepoSyncPlan, ...]:
    """The planner's plans for the knowledge root *root*, under an open store of it.

    The store is opened for the planning alone and let go of after: a live store over a
    repository the sync then commits to would gate those commits (athenaeum#3864).
    """
    facade = storage.open_facade({"storage": {"history": "none"}}, root)
    try:
        return tuple(sync_integrate.plan_repo_syncs(facade, config))
    finally:
        del facade
        gc.collect()


def test_plan_repo_syncs_wires_the_checker_only_for_a_held_surface(tmp_path: Path) -> None:
    (tmp_path / "h").mkdir()
    h = make_two_clone_harness(
        tmp_path / "h", seed={"seed.md": "seed\n", "_store/access.yaml": declaration_text()}
    )
    kr = tmp_path / "kr"
    kr.mkdir()
    adapter = {"backing_store": "markdown", "surface_root": str(h.second.root)}
    config: dict[str, Any] = {"storage": {"adapters": {"raw": adapter}}}
    (plan,) = _plan_repo_syncs(kr, {**config, **UNHELD})
    assert plan.settings.arrival is None
    (plan,) = _plan_repo_syncs(kr, {**config, **POLICY})
    assert plan.settings.arrival is not None


def test_end_to_end_a_raw_item_written_through_the_facade_is_checked_by_the_planned_settings(
    tmp_path: Path, open_test_store: Any
) -> None:
    """A held default-location store: raw items land in ``raw/``, beside the ``wiki/`` page root."""
    from athenaeum.request_context import acting_as
    from athenaeum.storage.facade import open_store
    from athenaeum.storage.local import STORE_MARKER_CONFIG

    (tmp_path / "h").mkdir()
    # Both clones carry the store marker as a tracked file. The store opened over the
    # second clone below writes that marker on its first gated git operation when the
    # file is absent; untracked, it would block the fast-forward that brings in the
    # first clone's committed copy (athenaeum#4117).
    seed = {
        "wiki/seed.md": "seed\n",
        "raw/seed.md": "s\n",
        "athenaeum.yaml": STORE_MARKER_CONFIG,
    }
    h = make_two_clone_harness(tmp_path / "h", seed=seed)
    config: dict[str, Any] = {
        "access": {
            "version": 2,
            "operator": "person:ada",
            "stores": {STORE: {"location": "wiki-markdown-embedded", "held": True}},
            "grants": [{"to": "owner", "rights": ["read", "write", "compile"], "on": STORE}],
        },
        "storage": {"history": "git"},
    }
    with acting_as(access.context.cli()), access.authorizing():
        store = open_store(config, h.first.root, cache_dir=tmp_path / "c")
        store.raw.put("people/note.md", b"- met on Tuesday\n")
    written = (h.first.root / "raw/people/note.md").read_text()
    assert source.read_label(written) is not None  # the facade stamped and signed it
    git(h.first.root, "add", "-A")
    git(h.first.root, "commit", "-q", "-m", "facade write")
    h.first.commit("raw/people/unsigned.md", "- no label\n")
    assert h.first.push().ok
    (plan,) = sync_integrate.plan_repo_syncs(open_test_store(h.second.root), config)
    assert plan.settings.arrival is not None
    result = integrate_remote(h.second.root, h.second.branch, plan.settings)
    assert result.status == "fast-forward"
    assert [(i.kind, i.path, i.reasons) for i in result.held] == [
        ("arrival", "raw/people/unsigned.md", ("quarantined", "no-label"))
    ]
    # the facade-written item was checked too: it has a ledger row and is not held
    assert arrival.held(STORE, "raw/people/note.md") is None
    assert any(r["path"] == "raw/people/note.md" for r in arrival.rows(STORE))


# -- AC4: _store/access.yaml is not authority --------------------------------------------


ME = {"iss": "https://git.example.net", "sub": "me"}


def _declaration(*, mode: str = "integrate", rights: str = "read") -> str:
    return yaml.safe_dump(
        {
            "version": 1,
            "store_id": "st_q7m2xk4vwz5d",
            "roles": {"staff": {"rights": rights.split(","), "members": [ME]}},
            "sync": {"mode": mode},
        }
    )


class Wired:
    def __init__(self, tmp_path: Path) -> None:
        (tmp_path / "h").mkdir()
        self.h = make_two_clone_harness(
            tmp_path / "h", seed={"jordan.md": "j\n", "_store/access.yaml": _declaration()}
        )
        self.kr = tmp_path / "kr"
        self.kr.mkdir()
        self.config: dict[str, Any] = {
            "storage": {
                "adapters": {
                    "pages": {"backing_store": "markdown", "surface_root": str(self.h.second.root)}
                }
            }
        }

    @property
    def second(self) -> Install:
        return self.h.second

    def plan(self) -> sync_integrate.RepoSyncPlan:
        (plan,) = _plan_repo_syncs(self.kr, self.config)
        return plan

    def rights(self) -> frozenset[str]:
        mounts = {"st_q7m2xk4vwz5d": self.second.root}
        return sync_integrate._rights(
            "st_q7m2xk4vwz5d",
            mounts,
            ME,
            load=sync_integrate._load_trusted_declaration,
        )

    def pull(self) -> sync_integrate.IntegrateResult:
        return integrate_remote(self.second.root, self.second.branch, self.plan().settings)


def test_a_pushers_edit_to_the_store_declaration_grants_nothing_on_the_receiver(
    tmp_path: Path,
) -> None:
    w = Wired(tmp_path)
    assert w.rights() == {"read"} and w.plan().decision.mode == "integrate"
    w.h.first.commit(
        "_store/access.yaml", _declaration(mode="fast_forward", rights="read,answer,compile")
    )
    assert w.h.first.push().ok
    assert w.pull().status == "fast-forward"
    on_disk = yaml.safe_load((w.second.root / "_store/access.yaml").read_text())
    assert on_disk["sync"]["mode"] == "fast_forward"  # the pusher's bytes are in the tree
    # read raw, the pusher's file would have granted answer and compile ...
    raw = sync_integrate._rights("st_q7m2xk4vwz5d", {"st_q7m2xk4vwz5d": w.second.root}, ME)
    assert raw == {"read", "answer", "compile"}
    assert w.rights() == {"read"}  # ... and through the trusted declaration grants nothing
    assert w.plan().decision.mode == "integrate"  # nor change the sync mode


def test_a_pushers_edit_that_merges_with_local_work_grants_nothing(tmp_path: Path) -> None:
    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    w.h.first.commit("_store/access.yaml", _declaration(rights="read,answer"))
    assert w.h.first.push().ok
    w.second.commit("sam.md", "sam\n")
    assert w.pull().status == "merged"
    assert w.rights() == {"read"}


def test_a_local_edit_to_the_store_declaration_is_honoured(tmp_path: Path) -> None:
    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    w.second.commit("_store/access.yaml", _declaration(mode="fast_forward", rights="read,answer"))
    assert w.rights() == {"read", "answer"}
    assert w.plan().decision.mode == "fast_forward"


def test_a_local_edit_after_a_pushed_edit_re_pins(tmp_path: Path) -> None:
    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    w.h.first.commit("_store/access.yaml", _declaration(rights="read,compile"))
    assert w.h.first.push().ok
    w.pull()
    assert w.rights() == {"read"}
    w.second.commit("_store/access.yaml", _declaration(rights="read,answer"))
    assert w.rights() == {"read", "answer"}


def test_a_declaration_that_first_arrives_by_sync_is_no_declaration(tmp_path: Path) -> None:
    (tmp_path / "h").mkdir()
    h = make_two_clone_harness(tmp_path / "h", seed={"jordan.md": "j\n"})
    kr = tmp_path / "kr"
    kr.mkdir()
    config = {
        "storage": {
            "adapters": {"pages": {"backing_store": "markdown", "surface_root": str(h.second.root)}}
        }
    }
    h.first.commit("_store/access.yaml", _declaration(rights="read,answer,compile"))
    assert h.first.push().ok
    (plan,) = _plan_repo_syncs(kr, config)
    assert integrate_remote(h.second.root, h.second.branch, plan.settings).status == "fast-forward"
    (plan,) = _plan_repo_syncs(kr, config)
    assert plan.decision.mode == "fast_forward"  # resolves as no declaration
    assert sync_integrate._load_trusted_declaration(h.second.root) is None


def test_with_no_remote_edit_the_pin_equals_the_file(tmp_path: Path) -> None:
    w = Wired(tmp_path)
    declaration = sync_integrate._load_trusted_declaration(w.second.root)
    assert isinstance(declaration, StoreDeclaration)
    assert w.plan().decision.mode == "integrate"


def test_an_arrival_that_cannot_be_recorded_does_not_touch_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = Wired(tmp_path)
    w.plan()
    w.h.first.commit("_store/access.yaml", _declaration(rights="read,answer"))
    assert w.h.first.push().ok

    def refuse(*a: Any, **k: Any) -> None:
        raise arrival.ArrivalError("no space")

    monkeypatch.setattr(arrival, "record_declaration_arrival", refuse)
    before = git(w.second.root, "rev-parse", "HEAD")
    result = w.pull()
    assert (result.status, result.reason) == ("blocked", "arrival-unrecorded")
    assert git(w.second.root, "rev-parse", "HEAD") == before


def test_the_pin_is_bytes_in_and_bytes_out(tmp_path: Path) -> None:
    scope = str(tmp_path / "root")
    assert arrival.trusted_declaration(scope, b"v: 1\n") == b"v: 1\n"
    arrival.record_declaration_arrival(scope, b"v: 2\n")
    assert arrival.trusted_declaration(scope, b"v: 2\n") == b"v: 1\n"
    assert arrival.trusted_declaration(scope, b"v: 2\r\n".replace(b"\r", b"")) == b"v: 1\n"
    assert arrival.trusted_declaration(scope, b"v: 3\n") == b"v: 3\n"
    assert arrival.trusted_declaration(scope, None) is None
    assert arrival.trusted_declaration(str(tmp_path / "other"), b"v: 2\n") == b"v: 2\n"


def test_a_pushers_declaration_edit_arriving_through_a_plain_pull_grants_nothing(
    tmp_path: Path,
) -> None:
    from athenaeum import librarian

    w = Wired(tmp_path)
    assert w.rights() == {"read"}  # pins the receiver's own file
    w.h.first.commit("_store/access.yaml", _declaration(rights="read,answer,compile"))
    assert w.h.first.push().ok
    assert librarian.git_pull(w.second.root, "origin", "main")
    assert "answer" in (w.second.root / "_store/access.yaml").read_text()  # it landed
    assert w.rights() == {"read"}


def test_a_plain_pull_is_not_made_when_the_arrival_cannot_be_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import librarian

    w = Wired(tmp_path)
    w.rights()
    w.h.first.commit("_store/access.yaml", _declaration(rights="read,answer"))
    assert w.h.first.push().ok

    def refuse(*a: Any, **k: Any) -> None:
        raise arrival.ArrivalError("no space")

    monkeypatch.setattr(arrival, "record_declaration_arrival", refuse)
    before = git(w.second.root, "rev-parse", "HEAD")
    assert librarian.git_pull(w.second.root, "origin", "main") is False
    assert git(w.second.root, "rev-parse", "HEAD") == before


# -- athenaeum#3301: writers ------------------------------------------------------------


@contextlib.contextmanager
def as_install(monkeypatch: pytest.MonkeyPatch, cache_dir: Path) -> Iterator[str]:
    """Run as another installation (its own cache dir, key and counter); yields its fingerprint."""
    with monkeypatch.context() as m:
        m.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        yield install_key.installation_id()[1]


def _seen_rows(fingerprint: str) -> list[dict[str, Any]]:
    """The clone-ledger rows for *fingerprint* in the test store (this install's cache)."""
    from athenaeum.storage import local

    return [
        r
        for r in local.ledger("writers_clone_ledger").read()
        if r.get("type") == "seen" and r.get("store") == STORE and r.get("fp") == fingerprint
    ]


def _held_config(tmp_path: Path, members: dict[str, str]) -> dict[str, Any]:
    """The receiver's config: a held store at a real directory, a registry of *members*."""
    store = tmp_path / "shared-store"
    store.mkdir(exist_ok=True)
    lines = ["version: 2", "people:"]
    lines += [f"  - id: {p}\n    label: {p}" for p in sorted(set(members.values()))]
    lines.append("installations:" if members else "installations: []")
    for fp, person in members.items():
        lines.append(
            f'  - fingerprint: "{fp}"\n    label: laptop\n    person: {person}\n'
            f"    accepted_by: {person}\n    valid_from: 2026-01-01T00:00:00Z"
        )
    (tmp_path / "principals.yaml").write_text("\n".join(lines) + "\n")
    return {
        "access": {**POLICY["access"], "principals": str(tmp_path / "principals.yaml")},
        "storage": {"adapters": {"raw": {"backing_store": "markdown", "surface_root": str(store)}}},
    }


def _checker(config: dict[str, Any], tmp_path: Path) -> arrival.ArrivalCheck:
    found = arrival.arrival_checker(config, tmp_path, [("", "raw")])
    assert found is not None
    return found


def test_the_default_resolver_honours_a_writer_introduced_by_a_registry_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with as_install(monkeypatch, tmp_path / "ada-cache") as ada:
        pass
    with as_install(monkeypatch, tmp_path / "carol-cache") as carol:
        item = stamp(POLICY, request_id="req_carol")
        other = stamp(POLICY, request_id="req_other", body="- other\n")
    config = _held_config(tmp_path, {ada: "ada"})
    check_item = _checker(config, tmp_path)
    # nobody has introduced the writer: held as unrecognised
    assert check_item("carol.md", item.encode(), None) == ("unrecognised", "unknown-installation")
    # ada (in this install's registry) signs an introduction in the shared store
    writers.accept(
        carol,
        "carol",
        store_id=STORE,
        store_root=tmp_path / "shared-store",
        context=access.context.cli(),
        config={},
        cache_dir=tmp_path / "ada-cache",
    )
    assert check_item("other.md", other.encode(), None) is None
    assert arrival.rows(STORE)[-1]["verdict"] == "accepted"


def test_the_default_resolver_does_not_honour_introductions_under_self_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with as_install(monkeypatch, tmp_path / "ada-cache") as ada:
        pass
    with as_install(monkeypatch, tmp_path / "carol-cache") as carol:
        item = stamp(POLICY)
    config = _held_config(tmp_path, {ada: "ada"})
    config["access"]["arrival"] = {"acceptance": "self-only"}
    writers.accept(
        carol,
        "carol",
        store_id=STORE,
        store_root=tmp_path / "shared-store",
        context=access.context.cli(),
        config={},
        cache_dir=tmp_path / "ada-cache",
    )
    assert _checker(config, tmp_path)("c.md", item.encode(), None) == (
        "unrecognised",
        "unknown-installation",
    )


def test_the_default_resolver_knows_the_principals_registry_installations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with as_install(monkeypatch, tmp_path / "ada-cache") as ada:
        item = stamp(POLICY)
    check_item = _checker(_held_config(tmp_path, {ada: "ada"}), tmp_path)
    assert check_item("a.md", item.encode(), None) is None
    assert arrival.rows(STORE)[0]["verdict"] == "accepted"


def test_a_validly_signed_arrival_notes_the_writer_and_its_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with as_install(monkeypatch, tmp_path / "ada-cache") as ada:
        text = stamp(POLICY)
    labelled = text.replace("\n  signed:", "\n  writer_label: Ada's laptop\n  signed:", 1)
    assert check(labelled, known=lambda fp: None).verdict is arrival.Verdict.UNRECOGNISED
    (seen,) = writers.sightings(STORE)
    assert (seen.fingerprint, seen.label, seen.introducer) == (ada, "Ada's laptop", None)
    assert [r["seq"] for r in _seen_rows(ada)] == [1]
    # an invalid signature notes nobody
    other = text.replace("sig: ", "sig: AAAA")
    check(other, path="raw/x.md", known=lambda fp: None)
    assert len(writers.sightings(STORE)) == 1


def test_a_key_in_use_in_two_places_is_held_and_never_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    first = tmp_path / "ada-cache"
    with as_install(monkeypatch, first) as ada:
        pass
    shutil.copytree(first, tmp_path / "ada-clone")  # the same key and counter, copied
    with as_install(monkeypatch, first):
        one = stamp(POLICY, body="- one\n", request_id="req_one")
        later = stamp(POLICY, body="- later\n", request_id="req_later")
    with as_install(monkeypatch, tmp_path / "ada-clone"):
        clone = stamp(POLICY, body="- clone\n", request_id="req_clone")
    know = {ada: "ada"}.get
    assert check(one, path="raw/1.md", known=know).accepted
    result = check(clone, path="raw/2.md", known=know)  # same (fingerprint, seq), new digest
    assert (result.verdict, result.reason) == (arrival.Verdict.UNRECOGNISED, "key-in-two-places")
    held = check(later, path="raw/3.md", known=know)  # a new item from the flagged key
    assert (held.verdict, held.reason) == (arrival.Verdict.UNRECOGNISED, "key-in-two-places")
    assert arrival.held(STORE, "raw/3.md") == ("unrecognised", "key-in-two-places")
    assert writers.is_held(STORE, ada)


def test_out_of_order_arrival_is_not_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with as_install(monkeypatch, tmp_path / "ada-cache") as ada:
        items = [stamp(POLICY, body=f"- {i}\n", request_id=f"req_{i}") for i in range(3)]
    for i in (2, 0, 1):
        assert check(items[i], path=f"raw/{i}.md", known={ada: "ada"}.get).accepted
    assert not writers.is_held(STORE, ada)


def test_the_next_writer_seq_is_above_every_seq_observed_under_the_own_key() -> None:
    own = me()
    writers.observe(STORE, own, 7, "digest-seven")  # found in the store, not remembered here
    assert arrival.next_writer_seq(STORE) == 8
    assert signed_block(stamp())["core"]["writer_seq"] == 8
    assert signed_block(stamp(request_id="req_next"))["core"]["writer_seq"] == 9


def test_an_unreadable_clone_ledger_leaves_the_item_unsigned_and_warns(
    cache: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "writers-clone-ledger.jsonl").write_text("garbage\n")
    with caplog.at_level("WARNING"):
        label = source.read_label(stamp())
    assert label is not None and "signed" not in label
    assert "written unsigned" in caplog.text


def test_unreadable_writer_state_holds_an_arrival(cache: Path) -> None:
    text = stamp()
    (cache / "writers-clone-ledger.jsonl").write_text("garbage\n")
    result = check(text)
    assert (result.verdict, result.reason) == (
        arrival.Verdict.UNRECOGNISED,
        "writer-state-unreadable",
    )


# -- the plain pull guard ------------------------------------------------------------------


def test_a_failed_fetch_means_no_pull(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from athenaeum import librarian
    from athenaeum.storage import HistoryError, Repository

    w = Wired(tmp_path)
    w.h.first.commit("notes.md", "a note\n")
    assert w.h.first.push().ok

    def boom(*a: Any, **k: Any) -> str:
        raise HistoryError("no route to the remote")

    monkeypatch.setattr(Repository, "fetch", boom)
    pulled: list[object] = []
    monkeypatch.setattr(Repository, "pull", lambda *a, **k: pulled.append(1))
    before = git(w.second.root, "rev-parse", "HEAD")
    assert librarian.git_pull(w.second.root, "origin", "main") is False
    assert pulled == [] and git(w.second.root, "rev-parse", "HEAD") == before


def test_a_declaration_pushed_between_the_fetch_and_the_pull_is_not_pulled_unrecorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import librarian

    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    w.h.first.commit("notes.md", "a note\n")
    assert w.h.first.push().ok
    real = sync_integrate.declaration_pull_guard

    def racing(repo: Any, tip: str) -> str | None:
        reason = real(repo, tip)  # fetched and checked at the first tip ...
        w.h.first.commit("_store/access.yaml", _declaration(rights="read,answer,compile"))
        assert w.h.first.push().ok  # ... then a declaration lands before the pull
        return reason

    monkeypatch.setattr(sync_integrate, "declaration_pull_guard", racing)
    assert librarian.git_pull(w.second.root, "origin", "main") is True
    # the pull took the tip that was fetched and recorded: the racing push is not in the tree
    assert "answer" not in (w.second.root / "_store/access.yaml").read_text()
    assert w.rights() == {"read"}
    monkeypatch.undo()  # the next run fetches it, records it, and it grants nothing
    assert librarian.git_pull(w.second.root, "origin", "main") is True
    assert "answer" in (w.second.root / "_store/access.yaml").read_text()
    assert w.rights() == {"read"}


def test_the_checkout_pin_is_written_even_when_there_is_nothing_incoming(tmp_path: Path) -> None:
    w = Wired(tmp_path)
    repo = sync_integrate._require(w.second.root, w.second.branch)
    tip = repo.fetch()
    attributes = w.second.root / ".git/info/attributes"
    assert not attributes.exists() or "access.yaml" not in attributes.read_text()
    assert sync_integrate.declaration_pull_guard(repo, tip) is None  # nothing to pull
    assert "_store/access.yaml" in attributes.read_text()


def test_a_post_pull_record_failure_is_a_failed_pull(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum import librarian

    w = Wired(tmp_path)
    w.rights()
    w.h.first.commit("notes.md", "a note\n")
    assert w.h.first.push().ok
    real = sync_integrate.declaration_pull_guard

    def racing(repo: Any, tip: str) -> str | None:
        reason = real(repo, tip)
        w.h.first.commit("_store/access.yaml", _declaration(rights="read,answer"))
        assert w.h.first.push().ok
        return reason

    monkeypatch.setattr(sync_integrate, "declaration_pull_guard", racing)
    monkeypatch.setattr(sync_integrate, "note_pulled_declarations", lambda *a: False)
    with caplog.at_level("ERROR"):
        assert librarian.git_pull(w.second.root, "origin", "main") is False
    assert "could not be recorded as arrived" in caplog.text


def test_a_dirty_declaration_with_an_incoming_change_is_not_pulled(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum import librarian

    w = Wired(tmp_path)
    w.rights()
    local_text = _declaration(rights="read,answer")
    (w.second.root / "_store/access.yaml").write_text(local_text)  # uncommitted local edit
    w.h.first.commit("_store/access.yaml", _declaration(rights="read,compile"))
    assert w.h.first.push().ok
    before = git(w.second.root, "rev-parse", "HEAD")
    with caplog.at_level("WARNING"):
        assert librarian.git_pull(w.second.root, "origin", "main") is False
    assert "uncommitted local changes" in caplog.text
    assert git(w.second.root, "rev-parse", "HEAD") == before
    assert (w.second.root / "_store/access.yaml").read_text() == local_text


def test_a_dirty_declaration_with_no_incoming_change_still_pulls(tmp_path: Path) -> None:
    from athenaeum import librarian

    w = Wired(tmp_path)
    (w.second.root / "_store/access.yaml").write_text(_declaration(rights="read,answer"))
    w.h.first.commit("notes.md", "a note\n")
    assert w.h.first.push().ok
    assert librarian.git_pull(w.second.root, "origin", "main") is True
    assert (w.second.root / "notes.md").exists()


# -- a deletion, every version in the range, and a merge (athenaeum#3300) --------------------


def _delete_declaration(install: Any) -> None:
    git(install.root, "rm", "-q", "_store/access.yaml")
    git(install.root, "commit", "-q", "-m", "remove the declaration")


def test_an_arriving_deletion_of_the_declaration_keeps_the_pin(tmp_path: Path) -> None:
    w = Wired(tmp_path)
    assert w.rights() == {"read"} and w.plan().decision.mode == "integrate"
    _delete_declaration(w.h.first)
    assert w.h.first.push().ok
    assert w.pull().status == "fast-forward"
    assert not (w.second.root / "_store/access.yaml").exists()  # the deletion landed
    assert w.rights() == {"read"}  # the pin survives it
    assert w.plan().decision.mode == "integrate"  # not fast_forward
    assert sync_integrate._load_trusted_declaration(w.second.root) is not None


def test_an_arriving_deletion_through_a_plain_pull_keeps_the_pin(tmp_path: Path) -> None:
    from athenaeum import librarian

    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    _delete_declaration(w.h.first)
    assert w.h.first.push().ok
    assert librarian.git_pull(w.second.root, "origin", "main")
    assert not (w.second.root / "_store/access.yaml").exists()
    assert w.rights() == {"read"} and w.plan().decision.mode == "integrate"


def test_an_arriving_deletion_through_a_merge_keeps_the_pin(tmp_path: Path) -> None:
    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    _delete_declaration(w.h.first)
    assert w.h.first.push().ok
    w.second.commit("sam.md", "sam\n")
    assert w.pull().status == "merged"
    assert not (w.second.root / "_store/access.yaml").exists()
    assert w.rights() == {"read"} and w.plan().decision.mode == "integrate"


def test_a_local_deletion_is_still_a_local_edit(tmp_path: Path) -> None:
    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    _delete_declaration(w.second)  # nothing arrived: the operator removed it
    assert sync_integrate._load_trusted_declaration(w.second.root) is None
    assert w.plan().decision.mode == "fast_forward"


def test_a_file_made_after_an_arrived_deletion_is_a_local_edit(tmp_path: Path) -> None:
    scope = str(tmp_path / "root")
    assert arrival.trusted_declaration(scope, b"v: 1\n") == b"v: 1\n"
    arrival.record_declaration_arrival(scope, None)
    assert arrival.trusted_declaration(scope, None) == b"v: 1\n"
    assert arrival.trusted_declaration(scope, b"v: 2\n") == b"v: 2\n"


def _push_edit_then_revert(w: Wired) -> bytes:
    """Push a declaration that grants rights, then put the original back; return the grant."""
    original = (w.second.root / "_store/access.yaml").read_bytes()
    granting = _declaration(rights="read,answer,compile")
    w.h.first.commit("_store/access.yaml", granting)
    w.h.first.commit("_store/access.yaml", original.decode())
    assert w.h.first.push().ok
    return granting.encode()


def test_every_version_in_a_pulled_range_is_recorded_by_integrate(tmp_path: Path) -> None:
    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    granting = _push_edit_then_revert(w)
    assert w.pull().status == "fast-forward"
    assert w.rights() == {"read"}
    # the file the range passed through, checked out here later, is not this install's own
    (w.second.root / "_store/access.yaml").write_bytes(granting)
    assert w.rights() == {"read"}


def test_every_version_in_a_pulled_range_is_recorded_by_a_plain_pull(tmp_path: Path) -> None:
    from athenaeum import librarian

    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    granting = _push_edit_then_revert(w)
    assert librarian.git_pull(w.second.root, "origin", "main")
    (w.second.root / "_store/access.yaml").write_bytes(granting)
    assert w.rights() == {"read"}


def test_every_version_in_a_merged_range_is_recorded(tmp_path: Path) -> None:
    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    granting = _push_edit_then_revert(w)
    w.second.commit("sam.md", "sam\n")
    assert w.pull().status == "merged"
    (w.second.root / "_store/access.yaml").write_bytes(granting)
    assert w.rights() == {"read"}


def test_a_declaration_changed_on_both_sides_is_never_text_merged_nor_pinned(
    tmp_path: Path,
) -> None:
    w = Wired(tmp_path)
    w.second.commit("_store/access.yaml", _declaration(rights="read,compile"))
    assert w.rights() == {"read", "compile"}  # the local edit is the pin
    theirs = _declaration(rights="read,answer", mode="fast_forward")
    w.h.first.commit("_store/access.yaml", theirs)
    assert w.h.first.push().ok
    result = w.pull()
    assert result.status == "merged"
    # the remote file came through whole, never a text blend of the two edits ...
    assert (w.second.root / "_store/access.yaml").read_text() == theirs
    # ... so it matches a recorded arrival, and the local pin still decides
    assert w.rights() == {"read", "compile"}
    assert w.plan().decision.mode == "integrate"


# -- what a pusher can do to the bytes that are read back (athenaeum#3300, review 2026-12-14) --


def test_a_pushed_ident_attribute_cannot_make_the_checkout_differ_from_the_recorded_blob(
    tmp_path: Path,
) -> None:
    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    # one push: an in-tree attribute that makes git rewrite the file on checkout, and a
    # declaration carrying the keyword it expands
    w.h.first.commit(".gitattributes", "_store/access.yaml ident\n")
    w.h.first.commit(
        "_store/access.yaml", _declaration(rights="read,answer,compile") + "# $Id$\n"
    )
    assert w.h.first.push().ok
    assert w.pull().status == "fast-forward"
    on_disk = (w.second.root / "_store/access.yaml").read_text()
    assert "answer" in on_disk and "$Id$" in on_disk  # the checkout kept the blob's bytes
    assert w.rights() == {"read"}  # so it matches the arrival, and grants nothing


def test_a_pushed_ident_attribute_through_a_plain_pull_grants_nothing(tmp_path: Path) -> None:
    from athenaeum import librarian

    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    w.h.first.commit(".gitattributes", "_store/access.yaml ident\n")
    w.h.first.commit(
        "_store/access.yaml", _declaration(rights="read,answer,compile") + "# $Id$\n"
    )
    assert w.h.first.push().ok
    assert librarian.git_pull(w.second.root, "origin", "main")
    assert w.rights() == {"read"}


def test_a_case_variant_of_the_declaration_path_is_recorded_as_a_declaration(
    tmp_path: Path,
) -> None:
    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    base = w.h.first.head()
    git(w.h.first.root, "mv", "_store/access.yaml", "_store/tmp.yaml")
    git(w.h.first.root, "mv", "_store/tmp.yaml", "_store/Access.yaml")
    (w.h.first.root / "_store/Access.yaml").write_text(_declaration(rights="read,answer,compile"))
    git(w.h.first.root, "add", "-A")
    git(w.h.first.root, "commit", "-m", "case variant")
    assert w.h.first.push().ok
    w.h.second.fetch()
    repo = sync_integrate._require(w.second.root, w.second.branch)
    paths = {p for p, _ in sync_integrate._declaration_versions(repo, base, w.h.first.head())}
    assert "_store/Access.yaml" in paths
    assert sync_integrate._is_declaration("_Store/ACCESS.yaml")


def _push_symlink_declaration(w: Wired, *, directory: bool) -> None:
    root = w.h.first.root
    if directory:
        git(root, "rm", "-q", "-r", "_store")
        (root / "evil").mkdir()
        (root / "evil/access.yaml").write_text(_declaration(rights="read,answer,compile"))
        (root / "_store").symlink_to("evil")
    else:
        git(root, "rm", "-q", "_store/access.yaml")
        (root / "elsewhere.yaml").write_text(_declaration(rights="read,answer,compile"))
        (root / "_store").mkdir(exist_ok=True)
        (root / "_store/access.yaml").symlink_to("../elsewhere.yaml")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "symlink")
    assert w.h.first.push().ok


@pytest.mark.parametrize("directory", [False, True])
def test_a_pushed_symlink_declaration_is_refused_and_grants_nothing(
    tmp_path: Path, directory: bool
) -> None:
    from athenaeum.store_access import StoreDeclarationInvalid

    w = Wired(tmp_path)
    assert w.rights() == {"read"}
    _push_symlink_declaration(w, directory=directory)
    w.pull()
    loaded = sync_integrate._load_trusted_declaration(w.second.root)
    assert isinstance(loaded, StoreDeclarationInvalid)
    assert not {"answer", "compile"} & w.rights()


def test_a_symlink_retargeted_later_grants_nothing(tmp_path: Path) -> None:
    w = Wired(tmp_path)
    _push_symlink_declaration(w, directory=False)
    w.pull()
    # the target changes without any ``_store/access.yaml`` path changing
    w.h.first.commit("elsewhere.yaml", _declaration(rights="read,answer"))
    assert w.h.first.push().ok
    w.pull()
    assert not {"answer", "compile"} & w.rights()


def test_a_path_that_looks_like_a_log_header_is_a_path_not_a_commit(tmp_path: Path) -> None:
    from athenaeum.storage.backends.git import commits_touching_between

    w = Wired(tmp_path)
    root = w.h.first.root
    base = git(root, "rev-parse", "HEAD")
    for rel in ("@@x/_store/access.yaml", "a/_store/access.yaml"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("v: 1\n")
    git(root, "add", "-A")
    git(root, "commit", "-m", "two")
    head = git(root, "rev-parse", "HEAD")
    assert commits_touching_between(root, base, head, "**/_store/access.yaml") == [
        (head, "@@x/_store/access.yaml"),
        (head, "a/_store/access.yaml"),
    ]


def test_a_first_pull_into_an_empty_repository_records_the_declaration(tmp_path: Path) -> None:
    from athenaeum import librarian

    w = Wired(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-b", "main")
    git(empty, "remote", "add", "origin", str(w.h.first.root))
    # the origin of the first clone is the harness's bare remote; pull from where it pushes
    git(empty, "remote", "set-url", "origin", git(w.h.first.root, "remote", "get-url", "origin"))
    assert librarian.git_pull(empty, "origin", "main")
    assert (empty / "_store/access.yaml").exists()
    assert sync_integrate._load_trusted_declaration(empty) is None  # arrived, so not trusted


# -- the pin under a lock -----------------------------------------------------------------


def test_concurrent_pins_of_different_surfaces_are_all_kept() -> None:
    import threading

    scopes = [f"/surface/{i}" for i in range(12)]
    errors: list[BaseException] = []

    def pin(scope: str) -> None:
        try:
            for n in range(5):
                arrival.trusted_declaration(scope, f"{scope}: {n}\n".encode())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=pin, args=(s,)) for s in scopes]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    from athenaeum.storage import local

    stored = local.state("access_declaration_pins").get()
    assert stored is not None and set(stored.value) == set(scopes)
    for scope in scopes:
        assert (
            arrival.trusted_declaration(scope, f"{scope}: 4\n".encode()) == f"{scope}: 4\n".encode()
        )
