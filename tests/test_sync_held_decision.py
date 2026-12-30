# SPDX-License-Identifier: Apache-2.0
"""The held-page decision kind in the store's decision queue (athenaeum#2995).

Two installs are built by the two-clone harness under ``tmp_path``; the remote is a
local bare directory and no model is called. All people and organisations are invented.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import librarian, storage, sync_integrate
from athenaeum.decisions import list_pending_decisions
from athenaeum.models import render_frontmatter
from athenaeum.store_decisions import load_queue, open_store_scope, queue_path, resolve_mounts
from athenaeum.sync_integrate import (
    DECISION_KIND_HELD_PAGE,
    HeldDecisionRefused,
    HeldItem,
    PageRoot,
    SyncSettings,
    answer_held_decision,
    integrate_remote,
    make_held_filer,
    push_after_compile,
)
from tests.fixtures.two_clone_harness import TwoCloneHarness, git, make_two_clone_harness
from tests.store_support import unopened_store

STORE = "st_q7m2xk4vwz5d"
ISS = "https://git.example.net"
ME = {"iss": ISS, "sub": "me"}
UID = "person-jordan-reyes"


def page(uid: str, name: str, body: str = "") -> str:
    meta: dict[str, Any] = {"uid": uid, "type": "person", "name": name, "access": "internal"}
    return render_frontmatter(meta) + (
        body or f"# {name}\n\n## Summary\n\n{name} works at Acme Corp.\n"
    )


BASE = page(UID, "Jordan Reyes")
GLOBEX = BASE.replace("works at Acme Corp.", "works at Globex.")
INITECH = BASE.replace("works at Acme Corp.", "works at Initech.")
DECLARATION = yaml.safe_dump(
    {
        "version": 1,
        "store_id": STORE,
        "roles": {"owner": {"rights": ["read", "compile", "answer"], "members": [ME]}},
        "sync": {"mode": "integrate"},
    }
)


class Env:
    def __init__(self, tmp_path: Path) -> None:
        (tmp_path / "h").mkdir()
        self.h: TwoCloneHarness = make_two_clone_harness(
            tmp_path / "h", seed={"wiki/jordan.md": BASE, "wiki/_store/access.yaml": DECLARATION}
        )
        self.kr = tmp_path / "kr"
        self.kr.mkdir()
        self.config: dict[str, Any] = {
            "owner": {"asserter": ME},
            "storage": {
                "adapters": {
                    "pages": {
                        "backing_store": "markdown",
                        "surface_root": str(self.h.second.root / "wiki"),
                    }
                }
            },
        }
        (self.kr / "athenaeum.yaml").write_text(yaml.safe_dump(self.config), encoding="utf-8")

    @property
    def repo_view(self) -> Any:
        """The view of the working tree the held page is in (athenaeum#3919)."""
        return storage.dir_view(self.h.second.root)

    @functools.cached_property
    def store(self) -> Any:
        """The open store over the knowledge root, opened on first use.

        Lazy because one test needs no open store over the root at all.
        """
        return storage.facade_for(self.kr, {"storage": {"history": "none"}})

    def settings(self) -> SyncSettings:
        filer = make_held_filer(
            self.h.second.root,
            (PageRoot("wiki"),),
            store=self.store,
            store_id=STORE,
            mounts=resolve_mounts(self.store, self.config),
            asserter=ME,
        )
        config = self.config
        kr = self.kr

        def file_under_store(*args: Any, **kwargs: Any) -> Any:
            # As the librarian wires it: the filing runs under the run's open store, with
            # the run's own config (athenaeum#3864, athenaeum#3646).
            with open_store_scope(kr, config):
                return filer(*args, **kwargs)

        return SyncSettings(
            page_roots=(PageRoot("wiki"),), sleep=lambda _s: None, file_held=file_under_store
        )

    def contested(self) -> None:
        self.h.first.commit("wiki/jordan.md", GLOBEX)
        self.h.second.commit("wiki/jordan.md", INITECH)
        assert push_after_compile(self.h.first.root, "main", SyncSettings()).ok

    def queue(self) -> list[dict]:
        return load_queue(self.store, STORE)

    def pages_text(self) -> str:
        return (self.h.second.root / "wiki" / "jordan.md").read_text()


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def _page_line(env: Env) -> str:
    message = git(env.h.second.root, "log", "-1", "--format=%B")
    (line,) = [ln for ln in message.splitlines() if ln.startswith("Athenaeum-Page:")]
    return line


# -- AC1, AC2: filed, with ids only, and the merge line carries the decision id --


def test_a_held_page_is_filed_in_the_owning_stores_queue_and_the_line_names_it(env: Env) -> None:
    env.contested()
    result = integrate_remote(env.h.second.root, "main", env.settings())
    assert result.status == "merged"
    (rec,) = env.queue()
    assert rec["kind"] == DECISION_KIND_HELD_PAGE and rec["store_id"] == STORE
    assert rec["disposition"] == "pending"
    d = rec["detail"]
    assert d["uid"] == UID and d["reasons"] == ["contested"]
    assert d["units"] and all(isinstance(u, str) for u in d["units"])
    assert (d["base"], d["local"], d["remote"]) == (
        result.held[0].base,
        result.held[0].local,
        result.held[0].remote,
    )
    for blob in (d["base"], d["local"], d["remote"]):
        assert git(env.h.second.root, "cat-file", "-t", blob) == "blob"
    assert result.held[0].decision == rec["id"]
    assert _page_line(env).endswith(f" decision={rec['id']}")
    assert re.match(r"^Athenaeum-Page: \S+ resolver=held reason=contested ", _page_line(env))
    # only this store's page is quoted; nothing from the page text but title and gist
    assert rec["other_pages"] == [] and [p["uid"] for p in rec["pages"]] == [UID]
    assert "Initech" not in queue_path(env.store, STORE).read_text()


# -- AC3: one listing, with the store ---------------------------------------


def test_the_decision_is_in_the_one_listing_with_its_store(env: Env) -> None:
    env.contested()
    integrate_remote(env.h.second.root, "main", env.settings())
    items = [i for i in list_pending_decisions(env.store) if i.get("store_id") == STORE]
    assert [i["payload"]["kind"] for i in items] == [DECISION_KIND_HELD_PAGE]
    assert items[0]["payload"]["detail"]["answers"] == ["keep-remote", "take-local", "merged"]


# -- AC4: an answer is one ordinary new commit; the published version stays until then


@pytest.mark.parametrize("answer", ["keep-remote", "take-local", "merged"])
def test_an_answer_is_applied_as_one_new_commit_and_closes_the_decision(
    env: Env, answer: str
) -> None:
    env.contested()
    integrate_remote(env.h.second.root, "main", env.settings())
    assert "Globex" in env.pages_text()  # the published version stays until answered
    head = env.h.second.head()
    (rec,) = env.queue()
    merged = GLOBEX.replace("works at Globex.", "works at Globex and Initech.")
    sha = answer_held_decision(
        env.repo_view,
        env.store,
        store_id=STORE,
        decision_id=rec["id"],
        answer=answer,
        text=merged if answer == "merged" else None,
        mounts=resolve_mounts(env.store, env.config),
        asserter=ME,
    )
    assert git(env.h.second.root, "rev-parse", "HEAD") == sha
    assert git(env.h.second.root, "rev-list", "--parents", "-n1", sha).split()[1:] == [head]
    expected = {"keep-remote": GLOBEX, "take-local": INITECH, "merged": merged}[answer]
    assert env.pages_text() == expected
    assert env.queue()[0]["disposition"] == f"answered-{answer}"
    assert [i for i in list_pending_decisions(env.store) if i.get("store_id") == STORE] == []
    assert push_after_compile(env.h.second.root, "main", SyncSettings()).ok


def test_an_answer_is_refused_when_the_page_moved_or_the_text_is_unusable(env: Env) -> None:
    env.contested()
    integrate_remote(env.h.second.root, "main", env.settings())
    (rec,) = env.queue()
    kw: dict[str, Any] = {"store_id": STORE, "decision_id": rec["id"]}
    with pytest.raises(HeldDecisionRefused) as bad:
        answer_held_decision(env.repo_view, env.store, answer="nonsense", **kw)
    assert bad.value.code == "bad_answer"
    with pytest.raises(HeldDecisionRefused) as no_text:
        answer_held_decision(
            env.repo_view, env.store, answer="merged", text="no frontmatter", **kw
        )
    assert no_text.value.code == "invalid_text"
    env.h.second.commit("wiki/jordan.md", GLOBEX + "\nlater edit\n")
    head = env.h.second.head()
    with pytest.raises(HeldDecisionRefused) as stale:
        answer_held_decision(env.repo_view, env.store, answer="take-local", **kw)
    assert stale.value.code == "stale"
    assert env.h.second.head() == head and env.queue()[0]["disposition"] == "pending"


def test_an_answer_with_a_value_nobody_cleared_is_refused(env: Env) -> None:
    """athenaeum#4002: nothing is written or committed, and the decision stays open."""
    policy = {"embedded": True, "recallable": True, "merge_eligible": True}
    env.config["storage"]["adapters"]["pages"]["corpus_policy"] = policy
    (env.kr / "athenaeum.yaml").write_text(yaml.safe_dump(env.config), encoding="utf-8")
    env.contested()
    integrate_remote(env.h.second.root, "main", env.settings())
    (rec,) = env.queue()
    head, before = env.h.second.head(), env.pages_text()
    value = "desk@mossreed.example.com"
    with pytest.raises(HeldDecisionRefused) as held:
        answer_held_decision(
            env.repo_view,
            env.store,
            store_id=STORE,
            decision_id=rec["id"],
            answer="merged",
            text=GLOBEX + f"\nWrite to {value}.\n",
            mounts=resolve_mounts(env.store, env.config),
            asserter=ME,
        )
    assert held.value.code == "held_for_privacy" and value not in str(held.value)
    assert env.h.second.head() == head and env.pages_text() == before
    assert env.queue()[0]["disposition"] == "pending"


def test_a_failed_commit_is_reported_though_the_old_text_is_held(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#4002: the published text came by git, so it was never checked."""
    policy = {"embedded": True, "recallable": True, "merge_eligible": True}
    env.config["storage"]["adapters"]["pages"]["corpus_policy"] = policy
    (env.kr / "athenaeum.yaml").write_text(yaml.safe_dump(env.config), encoding="utf-8")
    value = "desk@mossreed.example.com"
    env.h.first.commit("wiki/jordan.md", GLOBEX + f"\nWrite to {value}.\n")
    env.h.second.commit("wiki/jordan.md", INITECH)
    assert push_after_compile(env.h.first.root, "main", SyncSettings()).ok
    integrate_remote(env.h.second.root, "main", env.settings())
    (rec,) = env.queue()
    assert value in env.pages_text()

    def fail(*_args: Any, **_kwargs: Any) -> str:
        raise storage.HistoryError("the commit failed")

    monkeypatch.setattr(storage.Repository, "commit_paths", fail)
    with pytest.raises(storage.HistoryError, match="the commit failed"):
        answer_held_decision(
            env.repo_view,
            env.store,
            store_id=STORE,
            decision_id=rec["id"],
            answer="take-local",
            mounts=resolve_mounts(env.store, env.config),
            asserter=ME,
        )
    assert env.queue()[0]["disposition"] == "pending"
    assert value in git(env.h.second.root, "show", "HEAD:wiki/jordan.md")


# -- a store that does not grant compile refuses the answer's write (athenaeum#3864) --


def test_an_answer_into_a_store_without_compile_is_refused_with_a_clear_error(env: Env) -> None:
    env.contested()
    integrate_remote(env.h.second.root, "main", env.settings())
    (rec,) = env.queue()
    # The owner may still answer, but the declaration no longer grants compile.
    (env.h.second.root / "wiki" / "_store" / "access.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "store_id": STORE,
                "roles": {"owner": {"rights": ["read", "answer"], "members": [ME]}},
                "sync": {"mode": "integrate"},
            }
        ),
        encoding="utf-8",
    )
    # Rights are resolved once a run and a changed declaration takes effect at the next
    # one; the integrate above already resolved them while filing under the store
    # (athenaeum#3646), so the answer is a later run.
    from athenaeum.store_rights import reset_run_rights

    reset_run_rights()
    head = env.h.second.head()
    page_before = env.pages_text()
    with pytest.raises(HeldDecisionRefused) as refused:
        answer_held_decision(
            env.repo_view,
            env.store,
            store_id=STORE,
            decision_id=rec["id"],
            answer="take-local",
            mounts=resolve_mounts(env.store, env.config),
            asserter=ME,
        )
    assert refused.value.code == "no_compile"
    message = str(refused.value)
    assert rec["id"] in message and STORE in message  # what was refused
    assert "does not grant this install compile" in message  # why
    assert "nothing was written" in message
    assert "grant compile" in message and "_store/access.yaml" in message  # what to do
    assert "Traceback" not in message
    assert env.h.second.head() == head and env.pages_text() == page_before
    assert env.queue()[0]["disposition"] == "pending"


# -- AC5: deferred is not filed -----------------------------------------------


def test_a_deferred_page_is_not_filed(env: Env) -> None:
    seen: list[HeldItem] = []
    filer = make_held_filer(env.h.second.root, (PageRoot("wiki"),), store=env.store, store_id=STORE)

    def spy(item: HeldItem, title: str, gist: str) -> str | None:
        seen.append(item)
        return filer(item, title, gist)

    held = [HeldItem("page", ("deferred",), UID, path="wiki/jordan.md")]
    lines = [(UID, "resolver=held reason=deferred base=a local=b remote=c result=c")]
    out = sync_integrate._file_held_pages(env.h.second.root, "HEAD", held, lines, spy)
    assert seen == [] and env.queue() == [] and out == held
    assert "decision=" not in lines[0][1]


# -- AC6: a page settled by rule files nothing ---------------------------------


def test_a_page_settled_by_rule_produces_no_decision(env: Env) -> None:
    env.h.first.commit(
        "wiki/jordan.md", BASE.replace("name: Jordan Reyes", "name: Jordan Reyes\nstage: lead")
    )
    env.h.second.commit("wiki/jordan.md", BASE.replace("Acme Corp.", "Acme Corp, Lisbon."))
    assert push_after_compile(env.h.first.root, "main", SyncSettings()).ok
    result = integrate_remote(env.h.second.root, "main", env.settings())
    assert result.status == "merged" and result.held == ()
    assert env.queue() == []
    assert "decision=" not in git(env.h.second.root, "log", "-1", "--format=%B")


# -- AC7: filing twice does not duplicate --------------------------------------


def test_the_same_held_page_filed_twice_is_one_decision(env: Env) -> None:
    env.contested()
    first = integrate_remote(env.h.second.root, "main", env.settings())
    # A second run before it is answered, with the remote unchanged: the same page held again.
    held = first.held[0]
    filer = env.settings().file_held
    assert filer is not None
    again = filer(held, "Jordan Reyes", "")
    assert again == held.decision
    assert len(env.queue()) == 1


# -- wiring: a librarian run files it -------------------------------------------


def test_a_librarian_run_files_the_decision(env: Env) -> None:
    env.contested()
    state = librarian.SurfaceSyncState()
    librarian._maybe_pull_before_run(
        env.store, config=env.config, pull_before_run=True, dry_run=False, surface_sync=state
    )
    (rec,) = env.queue()
    assert rec["kind"] == DECISION_KIND_HELD_PAGE and rec["detail"]["uid"] == UID
    assert _page_line(env).endswith(f" decision={rec['id']}")


# -- review fixes -------------------------------------------------------------


@pytest.mark.parametrize("answer", ["take-local", "merged"])
def test_a_retry_after_the_commit_landed_but_closing_failed_closes_without_a_second_commit(
    env: Env, answer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.contested()
    integrate_remote(env.h.second.root, "main", env.settings())
    (rec,) = env.queue()
    text = GLOBEX.replace("works at Globex.", "works at Globex and Initech.")
    kw: dict[str, Any] = {
        "store_id": STORE,
        "decision_id": rec["id"],
        "answer": answer,
        "text": text if answer == "merged" else None,
    }
    real = sync_integrate.resolve_decision

    def boom(*a: Any, **k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(sync_integrate, "resolve_decision", boom)
    with pytest.raises(OSError):
        answer_held_decision(env.repo_view, env.store, **kw)
    monkeypatch.setattr(sync_integrate, "resolve_decision", real)
    landed = env.h.second.head()
    assert env.queue()[0]["disposition"] == "pending"
    assert answer_held_decision(env.repo_view, env.store, **kw) == landed
    assert env.h.second.head() == landed  # no second commit
    assert env.queue()[0]["disposition"] == f"answered-{answer}"


def test_a_decision_is_superseded_when_the_page_is_held_again_on_a_newer_version(
    env: Env,
) -> None:
    env.contested()
    first = integrate_remote(env.h.second.root, "main", env.settings())
    old = first.held[0].decision
    filer = env.settings().file_held
    assert filer is not None
    newer = HeldItem(
        "page",
        ("contested",),
        UID,
        first.held[0].base,
        first.held[0].local,
        "f" * 40,
        path="wiki/jordan.md",
    )
    new = filer(newer, "Jordan Reyes", "")
    assert new and new != old
    states = {r["id"]: r["disposition"] for r in env.queue()}
    assert states == {old: "superseded", new: "pending"}
    with pytest.raises(HeldDecisionRefused) as gone:
        answer_held_decision(
            env.repo_view, env.store, store_id=STORE, decision_id=old, answer="keep-remote"
        )
    assert gone.value.code == "not_pending"


def test_a_filer_with_no_open_store_logs_and_never_stops_the_sync(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    """athenaeum#3646: an unbound filing is refused; the filer logs it and files nothing,
    keeping its contract that it never stops a sync."""
    # A store no lookup finds, on purpose: ``env.store`` is an open store, and the point is
    # a knowledge root that has none (env.store is opened on first use, after this).
    filer = make_held_filer(
        env.h.second.root,
        (PageRoot("wiki"),),
        store=unopened_store(env.kr),
        store_id=STORE,
        asserter=ME,
    )
    item = HeldItem("page", ("conflict",), UID, path="wiki/jordan.md", local="b", remote="c")
    with caplog.at_level("WARNING"):
        assert filer(item, "Jordan", "gist") is None
    assert "not filed as a decision" in caplog.text
    assert env.queue() == []


def test_a_path_for_the_repository_is_refused_naming_the_view(env: Env) -> None:
    """athenaeum#3919: the page's working tree is passed as a view, never a path."""
    with pytest.raises(TypeError, match=r"storage\.dir_view"):
        answer_held_decision(
            env.h.second.root, env.store, store_id=STORE, decision_id="x", answer="keep-remote"
        )
